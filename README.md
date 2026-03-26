# FlashForge Adventurer 5M Network Print Tools

Tools for slicing, converting, and sending G-code to a FlashForge Adventurer 5M (AD5M) 3D printer over the network via the FlashForge TCP protocol (port 8899).

## The Problem

The AD5M runs **Klipper** internally but uses a custom SD file parser. PrusaSlicer generates G-code with **absolute extrusion (M82)** and **Marlin flavor**, which causes the SD parser to **deadlock** during playback. The printer stalls silently while reporting `BUILDING_FROM_SD`.

## The Fix

The AD5M requires:
- **Relative extrusion (`M83`)** instead of absolute (`M82`)
- **Center-origin coordinates** (-110,-110 to 110,110) instead of corner-origin (0-220)
- **Klipper G-code flavor**

## Tools

### `convert_for_ad5m.py`
Converts PrusaSlicer/Cura G-code to AD5M-compatible format:
- Converts absolute E values to relative (M83)
- Shifts coordinates to center-origin
- Adds FlashForge metadata header
- Inserts M400 queue drains to prevent parser deadlock

```bash
python3 convert_for_ad5m.py input.gcode
# -> produces input_ad5m.gcode
```

### `ff_print.py`
All-in-one tool: converts G-code and sends it to the printer.

```bash
python3 ff_print.py input.gcode              # convert + upload + print
python3 ff_print.py input.gcode --convert-only  # just convert
python3 ff_print.py input.gcode --no-start      # upload without starting
```

### `send_to_printer.py`
Uploads a pre-converted G-code file to the printer and starts printing.

```bash
python3 send_to_printer.py
```

### `stream_print.py`
Streams G-code over TCP with adaptive flow control (fallback if SD playback has issues).

### `stream_print_v2.py`
Alternative streamer using pipelined flow control with configurable pipeline depth.

```bash
python3 stream_print_v2.py input.gcode --pipeline 8
```

### `probe_printer.py`
Scans the printer for available network services (Moonraker, SSH, HTTP, FTP).

```bash
python3 probe_printer.py
```

### `ad5m_profile.ini`
PrusaSlicer profile for the AD5M with correct settings.

## PrusaSlicer Settings for AD5M

For future prints, use these PrusaSlicer settings to avoid needing conversion:

```ini
gcode_flavor = klipper
use_relative_e_distances = 1
bed_shape = -110x-110,110x-110,110x110,-110x110
```

## FlashForge TCP Protocol (Port 8899)

| Command | Description |
|---------|-------------|
| `~M601 S1` | Take control |
| `~M115` | Get printer info |
| `~M119` | Get status |
| `~M105` | Get temperatures |
| `~M114` | Get position |
| `~M27` | Get print progress |
| `~M28 <size> 0:/user/<file>` | Start file upload |
| `~M29` | End file upload |
| `~M23 0:/user/<file>` | Select file |
| `~M24` | Start print |
| `~M26` | Cancel print |
| `~M661` | List files |

## Key Findings

1. **G-code flavor matters**: The AD5M's SD parser cannot handle Marlin-style absolute extrusion. Use Klipper flavor with M83.
2. **3-second delay before M29**: After uploading, wait 3 seconds before sending the save command (per OrcaSlicer protocol analysis).
3. **Center origin**: The AD5M uses center-origin coordinates, not corner-origin.
4. **TCP streaming works as fallback**: Direct TCP command streaming (`~G1 X... Y... E...`) bypasses the SD parser entirely and works reliably with proper flow control.
