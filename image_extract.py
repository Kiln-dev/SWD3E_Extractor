#!/usr/bin/env python3
"""
Extract all sprites from SWD3E .tsw archives to PNG + manifest.json.

Usage:
    python image_extract.py <tsw_file> [output_dir]

The output directory defaults to <tsw_basename>_extracted/.
Each sprite is saved as <entry_name>/<entry_name>_sub<N>.png.
A manifest.json captures all metadata needed for re-injection.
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
    MAGIC, PALETTE_SIZE, read_full_toc, read_entry,
    parse_entry_header, read_palette, read_descriptor,
    decompress_sub, descriptor_base, DESCRIPTOR_SIZE,
)


def sanitize_filename(name):
    """Replace characters that are unsafe in filenames."""
    name = name.replace('\x00', '').replace('/', '_').replace('\\', '_')
    name = name.replace(':', '_').replace(' ', '_').replace('*', '_').replace('?', '_')
    name = name.replace('"', '_').replace('<', '_').replace('>', '_').replace('|', '_')
    return name or 'unnamed'


def save_sprite_png(rgba_rows, w, h, path):
    img = Image.new('RGBA', (w, h))
    for y, row in enumerate(rgba_rows):
        for x, px in enumerate(row):
            img.putpixel((x, y), px)
    img.save(path)


def extract_archive(tsw_path, output_dir):
    os.makedirs(output_dir, exist_ok=True)
    manifest = {
        'source': os.path.basename(tsw_path),
        'entries': [],
    }

    with open(tsw_path, 'rb') as f:
        # Preserve the raw header for re-injection
        f.seek(0)
        raw_header = f.read(24)
        manifest['header_hex'] = raw_header.hex()

        header_count, total_slots, all_records = read_full_toc(f)
        manifest['header_count'] = header_count
        manifest['total_slots'] = total_slots

        for toc_idx, (name, sz, off, eid) in enumerate(all_records):
            if sz == 0:
                continue

            entry = read_entry(f, off, sz)
            if len(entry) < 12:
                continue

            total, magic, nsubs, bpp, const = parse_entry_header(entry)
            if magic != MAGIC:
                continue

            safe_name = sanitize_filename(name)
            entry_dir = os.path.join(output_dir, safe_name)
            os.makedirs(entry_dir, exist_ok=True)

            palette = read_palette(entry) if bpp == 8 else None

            entry_info = {
                'name': name,
                'toc_index': toc_idx,
                'entry_id': eid,
                'bpp': bpp,
                'const': const,
                'nsubs': nsubs,
                'directory': safe_name,
                'subs': [],
            }

            if palette:
                entry_info['palette'] = [p for p in palette]

            for si in range(nsubs):
                desc = read_descriptor(entry, bpp, si)
                sub_info = {
                    'index': si,
                    'width': desc['width'],
                    'height': desc['height'],
                    'original_compressed_size': desc['compressed_size'],
                    'original_decompressed_size': desc['decompressed_size'],
                    'reserved_hex': desc['_raw'][12:32].hex(),
                }

                if desc['compressed_size'] == 0 or desc['data_offset'] == 0:
                    sub_info['status'] = 'empty'
                    entry_info['subs'].append(sub_info)
                    continue

                if desc['data_offset'] + desc['compressed_size'] > len(entry):
                    sub_info['status'] = 'truncated'
                    print(f"  WARNING: {name} sub{si} data truncated, skipping")
                    entry_info['subs'].append(sub_info)
                    continue

                try:
                    w, h, rows, flags, decomp = decompress_sub(entry, bpp, si, palette)

                    png_name = f"{safe_name}_sub{si}.png"
                    png_path = os.path.join(entry_dir, png_name)
                    save_sprite_png(rows, w, h, png_path)

                    sub_info['file'] = png_name
                    sub_info['flags'] = flags
                    sub_info['status'] = 'ok'

                    h256 = hashlib.sha256()
                    with open(png_path, 'rb') as pf:
                        for chunk in iter(lambda: pf.read(65536), b''):
                            h256.update(chunk)
                    sub_info['sha256'] = h256.hexdigest()

                    drawn = sum(1 for row in rows for px in row if px[3] > 0)
                    sub_info['drawn_pixels'] = drawn
                    sub_info['total_pixels'] = w * h

                except Exception as e:
                    sub_info['status'] = 'error'
                    sub_info['error'] = str(e)
                    print(f"  ERROR: {name} sub{si}: {e}")

                entry_info['subs'].append(sub_info)

            manifest['entries'].append(entry_info)
            ok = sum(1 for s in entry_info['subs'] if s.get('status') == 'ok')
            total_subs = len(entry_info['subs'])
            print(f"  {name}: {ok}/{total_subs} subs extracted ({bpp}bpp)")

    # Write manifest
    manifest_path = os.path.join(output_dir, 'manifest.json')
    with open(manifest_path, 'w', encoding='utf-8') as mf:
        json.dump(manifest, mf, indent=2, ensure_ascii=False)

    total_ok = sum(
        1 for e in manifest['entries']
        for s in e['subs']
        if s.get('status') == 'ok'
    )
    total_subs = sum(len(e['subs']) for e in manifest['entries'])
    print(f"\nExtracted {total_ok}/{total_subs} sub-sprites to {output_dir}/")
    print(f"Manifest: {manifest_path}")
    return manifest


def main():
    parser = argparse.ArgumentParser(description='Extract sprites from SWD3E .tsw archive')
    parser.add_argument('tsw_file', help='Path to .tsw archive file')
    parser.add_argument('output_dir', nargs='?', default=None,
                        help='Output directory (default: <basename>_extracted)')
    args = parser.parse_args()

    if not os.path.isfile(args.tsw_file):
        print(f"Error: {args.tsw_file} not found")
        sys.exit(1)

    if args.output_dir is None:
        base = os.path.splitext(os.path.basename(args.tsw_file))[0]
        args.output_dir = base + '_extracted'

    extract_archive(args.tsw_file, args.output_dir)


if __name__ == '__main__':
    main()
