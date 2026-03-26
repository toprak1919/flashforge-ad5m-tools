#!/usr/bin/env python3
"""
FlashForge Adventurer 5M -- Upload & Print G-code over TCP (port 8899)

This script handles the COMPLETE pipeline:
  1. Converts PrusaSlicer (marlin2, corner-origin, absolute-E) G-code into
     AD5M-compatible (klipper, center-origin, relative-E) G-code
  2. Uploads via the FlashForge M28/M29 protocol (raw 4096-byte chunks)
  3. Starts printing via M23

WHY SD PLAYBACK STALLS:
  The AD5M runs Klipper internally. Its firmware expects:
    - Center-origin coordinates (bed is -110,-110 to +110,+110)
    - Relative extrusion (M83), not absolute (M82)
    - Klipper-flavor G-code (no M82, different temp handling)
  PrusaSlicer with marlin2 flavor produces corner-origin (0,0 to 220,220)
  with absolute extrusion (M82). The Klipper firmware internally does a
  coordinate transform for the SD player, but it CHOKES on the M82 absolute
  extrusion values when they get large -- this is exactly why the print stalls
  at a consistent position (line ~31, E=1.81672).

THE FIX:
  Convert to relative extrusion and use Klipper-compatible start/end gcode
  that matches the OrcaSlicer AD5M profile.
"""

import socket
import sys
import os
import time
import re
import argparse


PRINTER_IP = "192.168.178.33"
PRINTER_PORT = 8899
TIMEOUT = 30
CHUNK_SIZE = 4096  # FlashForge protocol standard chunk size


# ---------------------------------------------------------------------------
# AD5M-compatible start/end G-code (from OrcaSlicer official AD5M profile)
# Uses center-origin coordinates, M83 relative extrusion
# ---------------------------------------------------------------------------

AD5M_START_GCODE = """\
M140 S{bed_temp}
M104 S{nozzle_temp}
G90
M83
G1 Z5 F6000
G1 E-0.2 F800
G1 X110 Y-110 F6000
G1 E2 F800
G1 Y-110 X55 Z0.25 F4800
G1 X-55 E8 F2400
G1 Y-109.6 F2400
G1 X55 E5 F2400
G1 Y-110 X55 Z0.45 F4800
G1 X-55 E8 F2400
G1 Y-109.6 F2400
G1 X55 E5 F2400
G92 E0
"""

AD5M_END_GCODE = """\
G1 E-3 F3600
G0 X50 Y50 F30000
M104 S0
M140 S0
G28 X Y Z
G91
M18
M84
"""


def send_cmd(sock, cmd, timeout=TIMEOUT):
    """Send a FlashForge ~command and read the response."""
    sock.sendall((cmd + "\r\n").encode())
    response = b""
    sock.settimeout(timeout)
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            data = sock.recv(4096)
            if not data:
                break
            response += data
            if b"ok" in response or b"Error" in response:
                break
    except socket.timeout:
        pass
    return response.decode(errors="replace").strip()


def convert_gcode(input_path, nozzle_temp=210, bed_temp=55):
    """
    Convert PrusaSlicer marlin2 G-code to AD5M Klipper-compatible format.

    Key transformations:
      1. Replace start gcode with AD5M-native version
      2. Convert absolute extrusion (M82) to relative extrusion (M83)
      3. Shift coordinates from corner-origin to center-origin (-110 offset)
      4. Strip M82, adjust M109/M190 handling
      5. Replace end gcode with AD5M-native version
    """
    with open(input_path, "r") as f:
        lines = f.readlines()

    output_lines = []
    in_start = True
    in_end = False
    last_e = 0.0  # Track absolute E for conversion to relative
    start_emitted = False
    coord_offset = 110.0  # Corner-origin to center-origin offset

    for raw_line in lines:
        line = raw_line.strip()

        # Skip empty lines and comments
        if not line:
            continue
        if line.startswith(";"):
            continue

        # --- PHASE 1: Replace start gcode ---
        if in_start:
            # Detect end of start sequence: first G1 with X/Y and E (actual print move)
            # The start gcode typically ends after G92 E0 and the first layer begins
            if not start_emitted:
                # Emit our AD5M start gcode
                output_lines.append(AD5M_START_GCODE.format(
                    nozzle_temp=nozzle_temp, bed_temp=bed_temp))
                start_emitted = True

            # Skip original start gcode lines (temps, homing, purge, setup)
            if line.startswith(("M140", "M104", "M190", "M109", "G28",
                                "G21", "G90", "M82", "M83", "M106 S255",
                                "M107")):
                continue
            if line.startswith("G92"):
                last_e = 0.0
                continue
            if line.startswith("G1") and ("X0 " in line or "X60 " in line or "X100 " in line) and "Z" not in line and "Y" not in line:
                # Purge line from start gcode (G1 X0 Y0, G1 X60 E9, G1 X100 E12.5)
                continue
            if line.startswith("G1 Z5 F3000") or line.startswith("G1 X0 Y0"):
                continue
            if line.startswith("G1 Z0.3"):
                continue
            if line.startswith("G1 Z.4") or line.startswith("G1 Z0.4"):
                # First Z move to layer height -- start of actual printing
                in_start = False
                # Fall through to process this line

        # --- PHASE 3: Detect end gcode ---
        if line.startswith("M107") and not in_start:
            # M107 followed by M104 S0 is the start of end gcode
            in_end = True
        if in_end:
            # Skip original end gcode, we'll append our own
            continue

        # --- PHASE 2: Transform print moves ---

        # Drop M82 (absolute extrusion) -- we use M83 (relative)
        if line == "M82":
            continue

        # Drop M83 if already present (we set it in start)
        if line == "M83":
            continue

        # Handle G92 E0 (reset extruder) -- in relative mode, just reset our tracker
        if line.startswith("G92"):
            match = re.search(r"E([-\d.]+)", line)
            if match:
                last_e = float(match.group(1))
            # Don't emit G92 E -- not needed in relative mode
            # (Klipper tracks relative E automatically)
            continue

        # Transform G1 moves: offset X/Y, convert E to relative
        if line.startswith(("G0 ", "G1 ", "G0\t", "G1\t")) or line in ("G0", "G1"):
            new_parts = []
            parts = line.split()
            cmd = parts[0]
            new_parts.append(cmd)

            for part in parts[1:]:
                if part.startswith("X"):
                    try:
                        x = float(part[1:])
                        new_parts.append("X{:.3f}".format(x - coord_offset))
                    except ValueError:
                        new_parts.append(part)
                elif part.startswith("Y"):
                    try:
                        y = float(part[1:])
                        new_parts.append("Y{:.3f}".format(y - coord_offset))
                    except ValueError:
                        new_parts.append(part)
                elif part.startswith("E"):
                    try:
                        e_abs = float(part[1:])
                        e_rel = e_abs - last_e
                        last_e = e_abs
                        # Only emit E if it's nonzero
                        if abs(e_rel) > 0.00001:
                            new_parts.append("E{:.5f}".format(e_rel))
                    except ValueError:
                        new_parts.append(part)
                else:
                    new_parts.append(part)

            output_lines.append(" ".join(new_parts))
            continue

        # Handle standalone F commands (G1 F1800 etc -- no move, just feedrate)
        if line.startswith("G1 F") and "X" not in line and "Y" not in line and "Z" not in line and "E" not in line:
            output_lines.append(line)
            continue

        # Pass through other commands as-is (M106, M107, M104, M140, etc)
        output_lines.append(line)

    # Append end gcode
    output_lines.append(AD5M_END_GCODE)

    return "\n".join(output_lines) + "\n"


def upload_and_print(gcode_data, remote_name, printer_ip=PRINTER_IP,
                     printer_port=PRINTER_PORT, start_print=True):
    """
    Upload G-code to AD5M via FlashForge TCP protocol and optionally start printing.

    Protocol (reverse-engineered from OrcaSlicer Flashforge.cpp):
      1. Connect to port 8899
      2. ~M601 S1        -- take control
      3. ~M115           -- get device info
      4. ~M640           -- Klipper connect (AD5M-specific!)
      5. ~M119           -- get status
      6. ~M28 <size> 0:/user/<filename>  -- begin file upload
      7. Send raw file data in 4096-byte chunks (no packet headers needed)
      8. ~M29            -- end file upload (with 3s delay before)
      9. ~M23 0:/user/<filename>  -- select and start print
    """
    file_bytes = gcode_data.encode("utf-8")
    file_size = len(file_bytes)

    print("Upload target: {}:{} -> 0:/user/{}".format(printer_ip, printer_port, remote_name))
    print("File size: {} bytes ({:.1f} MB)".format(file_size, file_size / 1024 / 1024))
    print()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(TIMEOUT)
    sock.connect((printer_ip, printer_port))
    print("[1/8] Connected to printer.")

    # Step 1: Take control
    resp = send_cmd(sock, "~M601 S1")
    print("[2/8] Control: {}".format(resp.replace("\n", " | ")))
    if "Control Success" not in resp and "ok" not in resp:
        print("ERROR: Could not take control. Response: {}".format(resp))
        sys.exit(1)

    # Step 2: Get device info
    resp = send_cmd(sock, "~M115")
    print("[3/8] Device info: {}".format(resp[:80].replace("\n", " | "))+"...")

    # Step 3: Klipper connect (critical for AD5M!)
    resp = send_cmd(sock, "~M640")
    print("[4/8] Klipper connect: {}".format(resp.replace("\n", " | ")))

    # Step 4: Check status
    resp = send_cmd(sock, "~M119")
    print("[5/8] Status: {}".format(resp.replace("\n", " | ")))
    if "BUILDING" in resp:
        print("WARNING: Printer appears to be busy!")
        print("  Full status: {}".format(resp))
        answer = input("  Continue anyway? [y/N]: ")
        if answer.lower() != "y":
            sock.close()
            sys.exit(0)

    # Step 5: Begin file transfer
    resp = send_cmd(sock, "~M28 {} 0:/user/{}".format(file_size, remote_name))
    print("[6/8] Transfer init: {}".format(resp.replace("\n", " | ")))
    if "Error" in resp or "failed" in resp:
        print("ERROR: Could not initiate transfer.")
        sys.exit(1)

    # Step 6: Send file data in 4096-byte chunks (raw, no packet headers)
    print("[7/8] Uploading G-code...")
    sent = 0
    offset = 0
    while offset < file_size:
        chunk_end = min(offset + CHUNK_SIZE, file_size)
        chunk = file_bytes[offset:chunk_end]
        sock.sendall(chunk)
        offset = chunk_end
        sent += len(chunk)
        pct = sent * 100 // file_size
        print("\r  Progress: {}% ({}/{} bytes)".format(pct, sent, file_size),
              end="", flush=True)
    print()

    # Step 7: End transfer (OrcaSlicer uses a 3-second delay before M29)
    print("  Waiting 3s before save (per protocol)...")
    time.sleep(3)
    resp = send_cmd(sock, "~M29")
    print("[8/8] Transfer complete: {}".format(resp.replace("\n", " | ")))

    if start_print:
        # Step 8: Select file and start print
        print()
        resp = send_cmd(sock, "~M23 0:/user/{}".format(remote_name))
        print("Print started: {}".format(resp.replace("\n", " | ")))
    else:
        print()
        print("File uploaded. To start print manually, send: ~M23 0:/user/{}".format(remote_name))

    sock.close()
    print()
    print("Done!")


def main():
    parser = argparse.ArgumentParser(
        description="Upload PrusaSlicer G-code to FlashForge AD5M and print",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  # Convert, upload, and print:
  python3 ff_print.py cable_winder.gcode

  # Convert only (save to file, don't upload):
  python3 ff_print.py cable_winder.gcode --convert-only

  # Upload a pre-converted file without re-converting:
  python3 ff_print.py cable_winder_ad5m.gcode --no-convert

  # Upload but don't start printing:
  python3 ff_print.py cable_winder.gcode --no-start

  # Custom temps:
  python3 ff_print.py cable_winder.gcode --nozzle-temp 205 --bed-temp 60
""")
    parser.add_argument("gcode_file", help="Path to PrusaSlicer G-code file")
    parser.add_argument("--ip", default=PRINTER_IP, help="Printer IP address")
    parser.add_argument("--port", type=int, default=PRINTER_PORT, help="Printer port")
    parser.add_argument("--nozzle-temp", type=int, default=210, help="Nozzle temp (default 210)")
    parser.add_argument("--bed-temp", type=int, default=55, help="Bed temp (default 55)")
    parser.add_argument("--convert-only", action="store_true",
                        help="Convert G-code and save to file, don't upload")
    parser.add_argument("--no-convert", action="store_true",
                        help="Skip conversion, upload file as-is")
    parser.add_argument("--no-start", action="store_true",
                        help="Upload only, don't start printing")
    parser.add_argument("--remote-name", default=None,
                        help="Filename on printer (default: same as input with _ad5m suffix)")
    parser.add_argument("--output", default=None,
                        help="Output path for converted file (default: input_ad5m.gcode)")

    args = parser.parse_args()

    printer_ip = args.ip
    printer_port = args.port

    input_path = args.gcode_file
    if not os.path.exists(input_path):
        print("ERROR: File not found: {}".format(input_path))
        sys.exit(1)

    base_name = os.path.splitext(os.path.basename(input_path))[0]

    if args.no_convert:
        # Upload as-is
        with open(input_path, "r") as f:
            gcode_data = f.read()
        remote_name = args.remote_name or os.path.basename(input_path)
        print("Skipping conversion, uploading as-is.")
    else:
        # Convert
        print("Converting G-code for AD5M...")
        print("  Input:  {}".format(input_path))
        gcode_data = convert_gcode(input_path, args.nozzle_temp, args.bed_temp)

        # Count lines for info
        line_count = gcode_data.count("\n")
        print("  Output: {} lines, {:.1f} MB".format(line_count, len(gcode_data) / 1024 / 1024))

        # Save converted file
        output_path = args.output or os.path.join(
            os.path.dirname(input_path),
            base_name + "_ad5m.gcode"
        )
        with open(output_path, "w") as f:
            f.write(gcode_data)
        print("  Saved:  {}".format(output_path))
        print()

        remote_name = args.remote_name or (base_name + "_ad5m.gcode")

    if args.convert_only:
        print("Conversion complete. Not uploading (--convert-only).")
        return

    upload_and_print(gcode_data, remote_name,
                     printer_ip=printer_ip, printer_port=printer_port,
                     start_print=not args.no_start)


if __name__ == "__main__":
    main()
