# SWD3E Image Tools

Tools for extracting and re-injecting sprite images from `.tsw` archive files.


## Requirements

- Python 3
- Pillow (`pip install Pillow`)
- python-lzo (`pip install python-lzo`)

## Extraction

```bash
python tools/image_extract.py <tsw_file> [output_dir]
```

Extracts all sprites to PNG files organised into per-entry subdirectories.
A `manifest.json` is written alongside the PNGs and is required for injection.

**Example:**

```bash
python tools/image_extract.py SWD3E/all_sys.tsw extracted/all_sys
```

Output structure:

```
extracted/all_sys/
  manifest.json
  m_角色面板底_001/
    m_角色面板底_001_sub0.png
  m_底圖_啟動選單01/
    m_底圖_啟動選單01_sub0.png
  ...
```

## Injection

```bash
python tools/image_inject.py <manifest.json> <original.tsw> <output.tsw> [--force]
```

Reads the manifest, detects which PNGs have been modified (by SHA-256 hash),
re-encodes only the changed entries, and writes a new `.tsw` archive.

**Arguments:**

| Argument | Description |
|---|---|
| `manifest.json` | The manifest produced by extraction |
| `original.tsw` | The **original, unmodified** `.tsw` archive |
| `output.tsw` | Path for the rebuilt archive |
| `--force` | Re-encode every entry, even if the PNG is unchanged |

**Example:**

```bash
python tools/image_inject.py extracted/all_sys/manifest.json SWD3E/all_sys.tsw SWD3E/all_sys_new.tsw
```

Without `--force`, unchanged entries are copied byte-for-byte from the
original archive. Only entries whose PNGs differ from the extraction-time
hash are re-encoded. This is the recommended mode of operation.

## Workflow

1. **Extract** the archive.
2. **Edit** the PNGs (keep filenames, dimensions, and directory structure intact).
3. **Inject** to produce a new `.tsw` file.
4. Replace the original in the game directory (keep a backup).

## Transparency

The sprite format uses **XRGB1555** (1 unused bit, 5 bits each for R/G/B).
Transparency is binary — each pixel is either fully opaque or fully transparent.
Semi-transparency / alpha blending is not supported.

Transparency is signalled by the pixel value `0x0000`. In the extracted PNGs
this is represented as alpha = 0 (fully transparent).

**Important:** Pure black `rgb(0, 0, 0)` cannot be distinguished from
transparent because all three 5-bit colour channels quantise to zero,
producing the same `0x0000` value. Opaque pixels that appear black in the
original game data are stored as very-near-black (e.g. `rgb(8, 8, 8)`).
When editing, avoid pure `#000000` for any pixel that should remain visible.
The minimum safe near-black value is approximately `rgb(8, 8, 8)`.
