#!/usr/bin/env python3
"""
Inject modified PNGs back into a SWD3E .tsw archive.

Usage:
    python image_inject.py <manifest.json> <original.tsw> <output.tsw>

Reads the manifest produced by image_extract.py, loads modified PNGs from the
same directory structure, re-encodes them, and rebuilds the .tsw archive with
updated TOC offsets and payload sizes.

The full TOC region (including empty placeholder slots) is preserved so the
game's archive loader sees the expected layout.
"""

import argparse
import hashlib
import json
import os
import struct
import sys

from PIL import Image

sys.path.insert(0, os.path.dirname(__file__))
from swd3e_codec import (
    MAGIC, HEADER_RESERVED, TOC_ENTRY_SIZE, SPRITE_HEADER_SIZE,
    PALETTE_SIZE, DESCRIPTOR_SIZE,
    read_full_toc, read_entry, parse_entry_header, read_palette,
    read_descriptor, descriptor_base, decompress_sub,
    rle_encode, build_palette_map, rgba_to_xrgb1555,
    compress_sub,
)
import lzo


def load_png_rgba(path, w, h):
    """Load a PNG and return list of RGBA rows matching (w, h)."""
    img = Image.open(path).convert('RGBA')
    if img.size != (w, h):
        raise ValueError(f"PNG size {img.size} != expected ({w}, {h})")
    rows = []
    for y in range(h):
        row = []
        for x in range(w):
            row.append(img.getpixel((x, y)))
        rows.append(row)
    return rows


def _png_sha256(path):
    """SHA-256 of a PNG file's raw bytes (for change detection)."""
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def inject_archive(manifest_path, original_tsw, output_tsw, force=False):
    manifest_dir = os.path.dirname(os.path.abspath(manifest_path))

    with open(manifest_path, 'r', encoding='utf-8') as mf:
        manifest = json.load(mf)

    with open(original_tsw, 'rb') as f:
        f.seek(0)
        original_header = f.read(HEADER_RESERVED)

        header_count, total_slots, all_records = read_full_toc(f)

        manifest_lookup = {}
        for me in manifest['entries']:
            manifest_lookup[me['toc_index']] = me

        # Phase 1: Build new entry payloads for modified entries
        new_entries = {}

        for toc_idx, (name, sz, off, eid) in enumerate(all_records):
            if toc_idx not in manifest_lookup:
                continue
            if sz == 0:
                continue

            me = manifest_lookup[toc_idx]
            entry = read_entry(f, off, sz)
            if len(entry) < 12:
                continue

            total, magic, nsubs, bpp, const = parse_entry_header(entry)
            if magic != MAGIC:
                continue

            palette = read_palette(entry) if bpp == 8 else None
            palette_map = build_palette_map(palette) if palette else None

            any_modified = False
            sub_data = []

            # Collect original descriptor reserved bytes for preservation
            orig_desc_reserved = []
            for si in range(nsubs):
                desc = read_descriptor(entry, bpp, si)
                orig_desc_reserved.append(desc['_raw'][12:32])

            for si, sub_manifest in enumerate(me['subs']):
                desc = read_descriptor(entry, bpp, si)
                w, h = desc['width'], desc['height']

                if sub_manifest.get('status') not in ('ok',):
                    if desc['compressed_size'] > 0 and desc['data_offset'] > 0:
                        try:
                            _, _, rows, flags, _ = decompress_sub(entry, bpp, si, palette)
                            sub_data.append((rows, w, h, flags))
                        except:
                            sub_data.append(([[(0, 0, 0, 0)] * w for _ in range(h)], w, h, 0x0010))
                    else:
                        sub_data.append(([[(0, 0, 0, 0)] * w for _ in range(h)], w, h, 0x0010))
                    continue

                png_name = sub_manifest.get('file')
                if not png_name:
                    _, _, rows, flags, _ = decompress_sub(entry, bpp, si, palette)
                    sub_data.append((rows, w, h, flags))
                    continue

                png_path = os.path.join(manifest_dir, me['directory'], png_name)
                flags = sub_manifest.get('flags', 0x8010)

                if not os.path.isfile(png_path):
                    print(f"  WARNING: {png_path} not found, using original")
                    _, _, rows, flags_orig, _ = decompress_sub(entry, bpp, si, palette)
                    sub_data.append((rows, w, h, flags_orig))
                    continue

                # Detect actual changes via SHA-256 stored in manifest
                if not force:
                    orig_hash = sub_manifest.get('sha256')
                    if orig_hash and _png_sha256(png_path) == orig_hash:
                        _, _, rows, flags_orig, _ = decompress_sub(entry, bpp, si, palette)
                        sub_data.append((rows, w, h, flags_orig))
                        continue

                try:
                    rows = load_png_rgba(png_path, w, h)
                    any_modified = True
                    sub_data.append((rows, w, h, flags))
                except Exception as e:
                    print(f"  ERROR loading {png_path}: {e}")
                    _, _, rows, flags_orig, _ = decompress_sub(entry, bpp, si, palette)
                    sub_data.append((rows, w, h, flags_orig))

            if not any_modified and not force:
                new_entries[toc_idx] = None
            else:
                new_entry = _rebuild_entry(
                    bpp, const, nsubs, palette, sub_data,
                    palette_map, orig_desc_reserved,
                )
                new_entries[toc_idx] = new_entry
                print(f"  {name}: rebuilt ({len(new_entry)} bytes, was {sz})")

        # Phase 2: Write new archive preserving full TOC layout
        _write_archive(original_header, header_count, total_slots,
                       all_records, f, new_entries, output_tsw)

    print(f"\nOutput written to {output_tsw}")


def _rebuild_entry(bpp, const, nsubs, palette, sub_data,
                   palette_map, orig_desc_reserved):
    """Build a complete entry from sub-sprite data, preserving descriptor
    reserved bytes and using the correct total_size formula."""
    compressed_list = []
    for rgba_rows, w, h, flags in sub_data:
        comp, decomp_sz = compress_sub(rgba_rows, w, h, bpp, flags, palette_map)
        compressed_list.append((comp, decomp_sz, w, h))

    dbase = descriptor_base(bpp)
    data_start = dbase + nsubs * DESCRIPTOR_SIZE

    out = bytearray()
    out += struct.pack('<I', 0)  # placeholder total_size
    out += struct.pack('<HHH H', MAGIC, nsubs, bpp, const)

    if bpp == 8 and palette:
        for px in palette:
            out += struct.pack('<H', px)

    pixel_blobs = bytearray()
    for i, (comp, decomp_sz, w, h) in enumerate(compressed_list):
        d_off = data_start + len(pixel_blobs)
        d_sz = len(comp)

        desc = bytearray(DESCRIPTOR_SIZE)
        struct.pack_into('<I', desc, 0, d_off)
        struct.pack_into('<I', desc, 4, d_sz)
        struct.pack_into('<I', desc, 8, decomp_sz)
        if i < len(orig_desc_reserved):
            desc[12:32] = orig_desc_reserved[i]
        struct.pack_into('<H', desc, 32, w)
        struct.pack_into('<H', desc, 34, h)
        out += desc

        pixel_blobs += comp

    out += pixel_blobs

    # The game's total_size uses 12-byte compact descriptors, not 36-byte:
    #   total_size = dbase + nsubs*12 + data_sum + 62
    # Which equals: len(out) + 62 - 24*nsubs
    total_size = len(out) + 62 - 24 * nsubs
    struct.pack_into('<I', out, 0, total_size)

    return bytes(out)


def _write_archive(original_header, header_count, total_slots,
                   all_records, orig_f, new_entries, output_path):
    """Write the rebuilt .tsw archive, preserving the full TOC region."""
    with open(output_path, 'wb') as out:
        out.write(original_header)
        out.write(struct.pack('<I', header_count))

        # Reserve the full TOC region (same size as original)
        toc_start = out.tell()
        out.write(bytearray(total_slots * TOC_ENTRY_SIZE))

        # Write entry payloads and track updated offsets
        updated_records = list(all_records)
        for toc_idx, (name, sz, off, eid) in enumerate(all_records):
            if sz == 0:
                continue

            current_offset = out.tell()

            if toc_idx in new_entries and new_entries[toc_idx] is not None:
                payload = new_entries[toc_idx]
            else:
                payload = read_entry(orig_f, off, sz)

            out.write(payload)
            updated_records[toc_idx] = (name, len(payload), current_offset, eid)

        # Go back and write the full TOC
        out.seek(toc_start)
        for name, size, offset, eid in updated_records:
            rec = bytearray(TOC_ENTRY_SIZE)
            if name:
                name_bytes = name.encode('cp950', errors='replace')[:20]
                rec[:len(name_bytes)] = name_bytes
            struct.pack_into('<III', rec, 20, size, offset, eid)
            out.write(rec)

    modified = sum(1 for v in new_entries.values() if v is not None)
    total_nonempty = sum(1 for _, sz, _, _ in all_records if sz > 0)
    print(f"  {modified} entries re-encoded, {total_nonempty - modified} copied verbatim")
    print(f"  TOC: {total_slots} slots preserved ({header_count} in header_count field)")


def main():
    parser = argparse.ArgumentParser(description='Inject modified PNGs into SWD3E .tsw archive')
    parser.add_argument('manifest', help='Path to manifest.json from extraction')
    parser.add_argument('original_tsw', help='Original .tsw archive')
    parser.add_argument('output_tsw', help='Output .tsw archive path')
    parser.add_argument('--force', action='store_true',
                        help='Re-encode all entries even if PNGs are unchanged')
    args = parser.parse_args()

    for path in [args.manifest, args.original_tsw]:
        if not os.path.isfile(path):
            print(f"Error: {path} not found")
            sys.exit(1)

    inject_archive(args.manifest, args.original_tsw, args.output_tsw, force=args.force)


if __name__ == '__main__':
    main()
