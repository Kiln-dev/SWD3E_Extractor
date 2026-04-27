"""
SWD3E sprite codec: LZO + RLE encode/decode for 8/16/24 bpp sprites.

TSW archive format:
  24 reserved bytes + u32 entry_count + TOC entries (44 bytes each)
  TOC: 20-byte CP950 name | u32 payload_size | u32 abs_offset | u32 entry_id | 12 reserved

Sprite entry:
  12-byte header: u32 total | u16 magic 0xABCD | u16 nsubs | u16 bpp | u16 const(12)
  8bpp only: 512-byte palette (256 x u16 XRGB1555)
  nsubs x 36-byte descriptors:
    u32 data_offset | u32 compressed_size | u32 decompressed_size
    20 reserved bytes | u16 width | u16 height

Pixel data (after LZO decompression) uses row-based RLE:
  u16 0xFFFF | u16 width | u16 height | u16 flags
  Per-row: u16 advance (& 0x7FFF = byte count for row including this field)
    Commands: u16 with top 2 bits as type
      0xC000 set -> transparent, count = cmd & 0x3FFF
      0xC000 clear -> literal pixels, count = cmd & 0x3FFF
        8bpp: count bytes (palette indices)
        16bpp/24bpp: count * 2 bytes (u16 XRGB1555)
      0x0000 -> end of row

Pixel format: XRGB1555 (bit 15 unused, 5 bits each for R/G/B).
The bpp header field indicates rendering depth, not storage width—16bpp and 24bpp
entries both store pixels as 2-byte XRGB1555; 8bpp uses 1-byte palette indices.
"""

import struct
import lzo


# ── colour helpers ──────────────────────────────────────────────────────────

def xrgb1555_to_rgba(px):
    """Decode a u16 XRGB1555 pixel to (R, G, B, A). px==0 is transparent."""
    if px == 0:
        return (0, 0, 0, 0)
    r = ((px >> 10) & 0x1F) * 255 // 31
    g = ((px >> 5) & 0x1F) * 255 // 31
    b = (px & 0x1F) * 255 // 31
    return (r, g, b, 255)


def rgba_to_xrgb1555(r, g, b, a):
    """Encode (R, G, B, A) to a u16 XRGB1555 value. Transparent if a==0."""
    if a == 0:
        return 0
    return (((r * 31 + 127) // 255) << 10) | (((g * 31 + 127) // 255) << 5) | ((b * 31 + 127) // 255)


# Legacy aliases
rgb565_to_rgba = xrgb1555_to_rgba
rgba_to_rgb565 = rgba_to_xrgb1555


# ── archive I/O ─────────────────────────────────────────────────────────────

HEADER_RESERVED = 24
TOC_ENTRY_SIZE = 44
SPRITE_HEADER_SIZE = 12
PALETTE_SIZE = 512  # 256 * 2 bytes for 8bpp
DESCRIPTOR_SIZE = 36
MAGIC = 0xABCD


def _parse_toc_record(rec):
    """Parse a single 44-byte TOC record into (name, size, offset, eid)."""
    name_bytes = rec[:20].split(b'\x00')[0]
    name = name_bytes.decode('cp950', errors='replace')
    size, offset, eid = struct.unpack_from('<III', rec, 20)
    return name, size, offset, eid


def read_toc(f):
    """Read non-empty TOC entries. Returns list of (name, size, offset, eid)."""
    _, _, records = read_full_toc(f)
    return [(n, s, o, e) for n, s, o, e in records if s > 0]


def read_full_toc(f):
    """Read the complete TOC region including empty slots.

    Returns (header_count, total_slots, records) where records is a list of
    (name, size, offset, eid) tuples for every slot (empty ones have size=0).
    """
    f.seek(HEADER_RESERVED)
    header_count = struct.unpack('<I', f.read(4))[0]

    # First pass: read header_count records to find minimum payload offset
    first_pass = []
    for _ in range(header_count):
        rec = f.read(TOC_ENTRY_SIZE)
        if len(rec) < TOC_ENTRY_SIZE:
            break
        first_pass.append(rec)

    offsets = []
    for rec in first_pass:
        sz = struct.unpack_from('<I', rec, 20)[0]
        off = struct.unpack_from('<I', rec, 24)[0]
        if sz > 0 and off > 0:
            offsets.append(off)

    if offsets:
        min_payload = min(offsets)
        total_slots = (min_payload - HEADER_RESERVED - 4) // TOC_ENTRY_SIZE
    else:
        total_slots = header_count

    if total_slots < header_count:
        total_slots = header_count

    # Read any remaining slots beyond header_count
    extra_recs = []
    for _ in range(total_slots - len(first_pass)):
        rec = f.read(TOC_ENTRY_SIZE)
        if len(rec) < TOC_ENTRY_SIZE:
            break
        extra_recs.append(rec)

    # Parse all records
    records = [_parse_toc_record(r) for r in first_pass + extra_recs]

    # Pad with empty entries if needed
    while len(records) < total_slots:
        records.append(('', 0, 0, 0))

    return header_count, total_slots, records


def read_entry(f, offset, size):
    """Read a raw sprite entry from the file."""
    f.seek(offset)
    return f.read(size)


def parse_entry_header(entry):
    """Parse the 12-byte sprite entry header. Returns (total, magic, nsubs, bpp, const)."""
    return struct.unpack_from('<IHHH H', entry, 0)


def read_palette(entry):
    """Read 256-entry XRGB1555 palette from an 8bpp entry (at offset 12)."""
    pal = []
    for i in range(256):
        pal.append(struct.unpack_from('<H', entry, 12 + i * 2)[0])
    return pal


def descriptor_base(bpp):
    """Byte offset where sub-sprite descriptors start."""
    return SPRITE_HEADER_SIZE + (PALETTE_SIZE if bpp == 8 else 0)


def read_descriptor(entry, bpp, sub_idx):
    """Read a single sub-sprite descriptor. Returns dict."""
    base = descriptor_base(bpp) + sub_idx * DESCRIPTOR_SIZE
    d_off = struct.unpack_from('<I', entry, base)[0]
    d_sz = struct.unpack_from('<I', entry, base + 4)[0]
    decomp_sz = struct.unpack_from('<I', entry, base + 8)[0]
    w = struct.unpack_from('<H', entry, base + 32)[0]
    h = struct.unpack_from('<H', entry, base + 34)[0]
    return {
        'data_offset': d_off, 'compressed_size': d_sz,
        'decompressed_size': decomp_sz, 'width': w, 'height': h,
        '_raw': entry[base:base + DESCRIPTOR_SIZE],
    }


# ── RLE decode ──────────────────────────────────────────────────────────────

def rle_decode(data, w, h, bpp, palette=None):
    """
    Decode RLE pixel data (after LZO decompression) into RGBA tuples.
    Returns list of rows, each a list of (r, g, b, a) tuples.

    All bpp variants store pixels as u16 XRGB1555, except 8bpp which uses
    1-byte palette indices (the palette entries themselves are XRGB1555).
    """
    pos = 8  # skip FFFF + w + h + flags
    pixel_bytes = 1 if bpp == 8 else 2
    rows = []

    for _ in range(h):
        if pos + 2 > len(data):
            rows.append([(0, 0, 0, 0)] * w)
            continue

        raw_adv = struct.unpack_from('<H', data, pos)[0]
        advance = raw_adv & 0x7FFF
        row_end = pos + advance
        pos += 2

        row = []
        while pos < row_end and len(row) < w:
            if pos + 2 > len(data):
                break
            cmd = struct.unpack_from('<H', data, pos)[0]
            pos += 2
            if cmd == 0:
                break
            count = cmd & 0x3FFF
            if cmd & 0xC000:
                row.extend([(0, 0, 0, 0)] * count)
            else:
                for _ in range(count):
                    if pos + pixel_bytes > len(data):
                        break
                    if bpp == 8:
                        idx = data[pos]
                        pos += 1
                        if palette:
                            row.append(xrgb1555_to_rgba(palette[idx]))
                        else:
                            row.append((idx, idx, idx, 255))
                    else:
                        px = struct.unpack_from('<H', data, pos)[0]
                        row.append(xrgb1555_to_rgba(px))
                        pos += 2

        row.extend([(0, 0, 0, 0)] * (w - len(row)))
        rows.append(row[:w])
        pos = row_end

    return rows


def decompress_sub(entry, bpp, sub_idx, palette=None):
    """
    Decompress a sub-sprite and decode its RLE data.
    Returns (width, height, rgba_rows, flags, decompressed_bytes).
    """
    desc = read_descriptor(entry, bpp, sub_idx)
    d_off, d_sz, decomp_sz = desc['data_offset'], desc['compressed_size'], desc['decompressed_size']
    w, h = desc['width'], desc['height']

    if d_sz == 0 or d_off == 0 or decomp_sz == 0:
        return w, h, [[(0, 0, 0, 0)] * w for _ in range(h)], 0, b''

    compressed = entry[d_off:d_off + d_sz]
    decompressed = lzo.decompress(compressed, False, decomp_sz)

    marker = struct.unpack_from('<H', decompressed, 0)[0]
    assert marker == 0xFFFF, f"Expected FFFF marker, got 0x{marker:04X}"

    dw = struct.unpack_from('<H', decompressed, 2)[0]
    dh = struct.unpack_from('<H', decompressed, 4)[0]
    flags = struct.unpack_from('<H', decompressed, 6)[0]

    rgba_rows = rle_decode(decompressed, dw, dh, bpp, palette)
    return dw, dh, rgba_rows, flags, decompressed


# ── RLE encode ──────────────────────────────────────────────────────────────

def _pixel_is_transparent(px):
    return px[3] == 0


def _encode_pixel(px, bpp, palette_map=None):
    """Encode a single RGBA pixel to bytes for the given bpp.

    8bpp emits a 1-byte palette index; 16bpp and 24bpp both emit a u16 XRGB1555.
    """
    if bpp == 8:
        if palette_map is not None:
            rgb = (px[0], px[1], px[2])
            idx = palette_map.get(rgb, 0)
            return bytes([idx])
        return bytes([0])
    return struct.pack('<H', rgba_to_xrgb1555(*px))


def rle_encode(rows, w, h, bpp, flags, palette_map=None):
    """
    Encode RGBA rows into the RLE+FFFF format (before LZO compression).
    Returns bytes.
    """
    out = bytearray()
    out += struct.pack('<HHH H', 0xFFFF, w, h, flags)

    for row in rows:
        row_buf = bytearray()
        col = 0
        while col < w:
            if _pixel_is_transparent(row[col]):
                # count consecutive transparent pixels
                end = col
                while end < w and _pixel_is_transparent(row[end]):
                    end += 1
                count = end - col
                row_buf += struct.pack('<H', 0xC000 | count)
                col = end
            else:
                end = col
                while end < w and not _pixel_is_transparent(row[end]):
                    end += 1
                count = end - col
                row_buf += struct.pack('<H', count)
                for c in range(col, end):
                    row_buf += _encode_pixel(row[c], bpp, palette_map)
                col = end

        row_buf += struct.pack('<H', 0)  # end-of-row
        advance = 2 + len(row_buf)  # 2 for the advance field itself

        # Preserve the high bit flag: set if row contains any opaque pixels
        has_opaque = any(not _pixel_is_transparent(px) for px in row)
        adv_word = advance | (0x8000 if has_opaque else 0)

        out += struct.pack('<H', adv_word)
        out += row_buf

    out += b'\x00\x00'  # 2-byte terminator (present in all original sub-sprites)
    return bytes(out)


def compress_sub(rgba_rows, w, h, bpp, flags, palette_map=None):
    """
    Encode RGBA data into RLE, then LZO-compress.
    Returns (compressed_bytes, decompressed_size).
    """
    rle_data = rle_encode(rgba_rows, w, h, bpp, flags, palette_map)
    compressed = lzo.compress(rle_data, 1, False)
    return compressed, len(rle_data)


# ── palette helpers ─────────────────────────────────────────────────────────

def build_palette_map(palette):
    """Build a reverse map from (r,g,b) -> palette index for 8bpp encoding."""
    pmap = {}
    for idx, px1555 in enumerate(palette):
        rgba = xrgb1555_to_rgba(px1555)
        rgb = (rgba[0], rgba[1], rgba[2])
        if rgb not in pmap:
            pmap[rgb] = idx
    return pmap


# ── entry rebuild ───────────────────────────────────────────────────────────

def rebuild_entry(original_entry, bpp, sub_data_list, palette=None):
    """
    Rebuild a complete entry from modified sub-sprite data.
    sub_data_list: list of (rgba_rows, w, h, flags) per sub-sprite.
    Returns the new entry bytes.
    """
    _, magic, nsubs, entry_bpp, const = parse_entry_header(original_entry)
    assert magic == MAGIC
    assert entry_bpp == bpp
    assert len(sub_data_list) == nsubs

    palette_map = None
    if bpp == 8 and palette:
        palette_map = build_palette_map(palette)

    # Build compressed pixel data for each sub
    compressed_list = []
    for rgba_rows, w, h, flags in sub_data_list:
        comp, decomp_sz = compress_sub(rgba_rows, w, h, bpp, flags, palette_map)
        compressed_list.append((comp, decomp_sz, w, h))

    # Compute layout
    dbase = descriptor_base(bpp)
    data_start = dbase + nsubs * DESCRIPTOR_SIZE

    # Build entry
    out = bytearray()

    # Placeholder for total_size (will fill at end)
    out += struct.pack('<I', 0)
    out += struct.pack('<HHH H', MAGIC, nsubs, bpp, const)

    # Palette for 8bpp
    if bpp == 8:
        if palette:
            for px in palette:
                out += struct.pack('<H', px)
        else:
            out += original_entry[12:12 + PALETTE_SIZE]

    # Build descriptors and pixel data
    pixel_blobs = bytearray()
    for i, (comp, decomp_sz, w, h) in enumerate(compressed_list):
        d_off = data_start + len(pixel_blobs)
        d_sz = len(comp)

        desc = bytearray(DESCRIPTOR_SIZE)
        struct.pack_into('<I', desc, 0, d_off)
        struct.pack_into('<I', desc, 4, d_sz)
        struct.pack_into('<I', desc, 8, decomp_sz)
        struct.pack_into('<H', desc, 32, w)
        struct.pack_into('<H', desc, 34, h)
        out += desc

        pixel_blobs += comp

    out += pixel_blobs

    # Set total_size
    struct.pack_into('<I', out, 0, len(out))

    return bytes(out)
