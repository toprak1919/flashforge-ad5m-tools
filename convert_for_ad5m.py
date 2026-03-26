#!/usr/bin/env python3
"""
Convert PrusaSlicer G-code to FlashForge AD5M SD-compatible format.

Root cause of the SD stall: The AD5M's custom SD parser (which wraps Klipper)
has a command-queue backpressure bug. When the parser reads a burst of rapid
short G1 moves from the file faster than Klipper's motion planner can consume
them, it deadlocks instead of waiting. FlashPrint-generated files don't hit
this because they use a different G-code structure.

This converter applies three fixes:
  1. Adds FlashForge-compatible header metadata (so the parser initializes
     its buffers/state correctly).
  2. Converts from absolute E with frequent G92 E0 resets to relative
     extrusion (M83), which eliminates the G92 E0 calls that FlashForge's
     parser may mishandle.
  3. Inserts M400 (wait-for-moves-to-finish) commands at strategic points
     to periodically drain the motion queue and prevent the backpressure
     deadlock.

Usage:
    python3 convert_for_ad5m.py input.gcode [output.gcode]
    python3 convert_for_ad5m.py cable_winder.gcode
      -> creates cable_winder_ad5m.gcode
"""

import sys
import os
import math


def parse_gcode_params(line):
    """Parse G-code line into dict of parameter -> value."""
    params = {}
    parts = line.split()
    if not parts:
        return params
    params['cmd'] = parts[0]
    for p in parts[1:]:
        if p.startswith(';'):
            break
        if len(p) >= 2:
            params[p[0]] = p[1:]
    return params


def calculate_metadata(lines):
    """Calculate print metadata for the FlashForge header."""
    max_z = 0
    layer_count = 0
    total_extrusion = 0
    last_e = 0
    total_time_s = 0
    last_x, last_y, last_z_pos = 0, 0, 0
    current_f = 1000  # default feedrate mm/min

    for line in lines:
        stripped = line.split(';')[0].strip()

        if ';LAYER_CHANGE' in line:
            layer_count += 1

        if stripped.startswith('G92'):
            params = parse_gcode_params(stripped)
            if 'E' in params:
                try:
                    last_e = float(params['E'])
                except ValueError:
                    pass
            continue

        if stripped.startswith('G1') or stripped.startswith('G0'):
            params = parse_gcode_params(stripped)

            if 'F' in params:
                try:
                    current_f = float(params['F'])
                except ValueError:
                    pass

            new_x = float(params['X']) if 'X' in params else last_x
            new_y = float(params['Y']) if 'Y' in params else last_y
            new_z = float(params['Z']) if 'Z' in params else last_z_pos

            if new_z > max_z:
                max_z = new_z

            # Calculate move distance for time estimate
            dx = new_x - last_x
            dy = new_y - last_y
            dz = new_z - last_z_pos
            dist = math.sqrt(dx * dx + dy * dy + dz * dz)
            if dist > 0 and current_f > 0:
                total_time_s += dist / (current_f / 60.0)

            last_x, last_y, last_z_pos = new_x, new_y, new_z

            if 'E' in params:
                try:
                    e = float(params['E'])
                    if e > last_e:
                        total_extrusion += (e - last_e)
                    last_e = e
                except ValueError:
                    pass

    return {
        'max_z': max_z,
        'layer_count': layer_count,
        'total_extrusion_mm': total_extrusion,
        'total_time_s': total_time_s,
    }


def make_flashforge_header(metadata, nozzle_temp=210, bed_temp=55):
    """Generate a FlashForge-compatible header."""
    filament_mm = metadata['total_extrusion_mm']
    filament_volume = math.pi * (1.75 / 2) ** 2 * filament_mm  # mm3
    time_s = int(metadata['total_time_s'])

    header = []
    header.append(';Header Start')
    header.append(';header_type: 3d')
    header.append(';tool_count: 1')
    header.append(';machine_type: Adventurer 5M')
    header.append(f';right_extruder_temperature: {nozzle_temp}')
    header.append(';left_extruder_temperature: 0')
    header.append(f';platform_temp: {bed_temp}')
    header.append(f';filament_used: {filament_mm:.2f}')
    header.append(f';layer_height: 0.20')
    header.append(f';max_z: {metadata["max_z"]:.2f}')
    header.append(f';layer_count: {metadata["layer_count"]}')
    header.append(f';print_time: {time_s}')
    header.append(f';right_nozzle_diameter: 0.40')
    header.append(';Header End')
    header.append('')
    return header


def convert_to_relative_e(lines):
    """
    Convert absolute E extrusion to relative (M83) and remove G92 E0 resets.
    Also inserts M400 queue-drain commands at layer changes and after the
    start sequence.
    """
    output = []
    last_e = 0.0
    in_start_gcode = True
    e_is_absolute = True  # PrusaSlicer default
    moves_since_drain = 0
    M400_INTERVAL = 200  # insert M400 every N movement commands

    for line in lines:
        stripped = line.strip()
        code_part = stripped.split(';')[0].strip()

        # Pass through pure comments, but check for LAYER_CHANGE first
        if not code_part:
            if ';LAYER_CHANGE' in stripped:
                output.append('M400 ; queue drain before layer change')
                moves_since_drain = 0
            output.append(stripped)
            continue

        # Handle M82 (absolute E) -> convert to M83 (relative E)
        if code_part == 'M82':
            output.append('M83 ; relative extrusion (converted from M82)')
            e_is_absolute = False
            last_e = 0.0
            continue

        # Handle M83 (already relative)
        if code_part == 'M83':
            output.append(stripped)
            e_is_absolute = False
            last_e = 0.0
            continue

        # Remove G92 E0 resets (not needed with relative E) --
        # but ONLY after we've switched to M83. Before that, keep them
        # because the start gcode may rely on absolute E positioning.
        if code_part.startswith('G92'):
            params = parse_gcode_params(code_part)
            if 'E' in params:
                e_val = float(params['E'])
                last_e = e_val
                has_other = any(k in params for k in ['X', 'Y', 'Z'])
                if not has_other and not e_is_absolute:
                    # We're in M83 mode: G92 E resets are unnecessary
                    output.append(f'; [removed] {stripped}')
                    continue
            output.append(stripped)
            continue

        # Convert G1/G0 E values from absolute to relative
        if code_part.startswith('G1') or code_part.startswith('G0'):
            params = parse_gcode_params(code_part)

            if 'E' in params and not e_is_absolute:
                try:
                    abs_e = float(params['E'])
                    rel_e = abs_e - last_e
                    last_e = abs_e

                    # Rebuild the line with relative E
                    new_parts = [params['cmd']]
                    for p in code_part.split()[1:]:
                        if p.startswith(';'):
                            break
                        if p[0] == 'E':
                            new_parts.append(f'E{rel_e:.5f}')
                        else:
                            new_parts.append(p)
                    # Preserve inline comment
                    comment_idx = stripped.find(';')
                    if comment_idx >= 0:
                        new_parts.append(stripped[comment_idx:])
                    output.append(' '.join(new_parts))
                except ValueError:
                    output.append(stripped)
            else:
                output.append(stripped)

            # Track moves for periodic M400 insertion
            if any(k in params for k in ['X', 'Y', 'Z', 'E']):
                moves_since_drain += 1

            if moves_since_drain >= M400_INTERVAL:
                output.append('M400 ; queue drain')
                moves_since_drain = 0

            continue

        # End of start sequence detection: insert M400 before first print move
        if in_start_gcode and code_part.startswith('M106'):
            output.append(stripped)
            output.append('M400 ; drain queue after start sequence')
            in_start_gcode = False
            continue

        # All other commands pass through
        output.append(stripped)

    return output


def main():
    if len(sys.argv) < 2:
        print(f'Usage: {sys.argv[0]} input.gcode [output.gcode]')
        sys.exit(1)

    input_file = sys.argv[1]
    if len(sys.argv) >= 3:
        output_file = sys.argv[2]
    else:
        base, ext = os.path.splitext(input_file)
        output_file = f'{base}_ad5m{ext}'

    print(f'Input:  {input_file}')
    print(f'Output: {output_file}')
    print()

    with open(input_file) as f:
        lines = f.readlines()

    print(f'Input lines: {len(lines)}')

    # Step 1: Calculate metadata
    print('Calculating metadata...')
    metadata = calculate_metadata(lines)
    print(f'  Layers: {metadata["layer_count"]}')
    print(f'  Max Z:  {metadata["max_z"]:.2f}mm')
    print(f'  Filament: {metadata["total_extrusion_mm"]:.1f}mm')
    print(f'  Est time: {metadata["total_time_s"]/60:.0f}min')
    print()

    # Step 2: Extract temperature values from start gcode
    nozzle_temp = 210
    bed_temp = 55
    for line in lines[:30]:
        stripped = line.strip()
        if stripped.startswith('M104 S') or stripped.startswith('M109 S'):
            try:
                nozzle_temp = int(stripped.split('S')[1].split()[0])
            except (ValueError, IndexError):
                pass
        if stripped.startswith('M140 S') or stripped.startswith('M190 S'):
            try:
                bed_temp = int(stripped.split('S')[1].split()[0])
            except (ValueError, IndexError):
                pass

    # Step 3: Generate header
    header = make_flashforge_header(metadata, nozzle_temp, bed_temp)

    # Step 4: Strip PrusaSlicer header comments (keep the gcode body)
    body_start = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        code = stripped.split(';')[0].strip()
        if code and (code[0] in 'GMgm'):
            body_start = i
            break

    # Step 5: Strip PrusaSlicer config footer
    body_end = len(lines)
    for i in range(len(lines) - 1, 0, -1):
        if '; prusaslicer_config = end' in lines[i]:
            # Go back to find '; prusaslicer_config = begin'
            for j in range(i, max(0, i - 500), -1):
                if '; prusaslicer_config = begin' in lines[j]:
                    body_end = j
                    break
            break

    body_lines = lines[body_start:body_end]
    print(f'Body lines (stripped header/footer): {len(body_lines)}')

    # Step 6: Convert E values and insert M400 drains
    print('Converting to relative extrusion + inserting queue drains...')
    converted = convert_to_relative_e(body_lines)
    print(f'Converted lines: {len(converted)}')

    # Step 7: Combine header + converted body
    final = header + converted

    # Step 8: Write output with Unix line endings (LF only)
    with open(output_file, 'w', newline='\n') as f:
        for line in final:
            f.write(line + '\n')

    output_size = os.path.getsize(output_file)
    print()
    print(f'Written: {output_file}')
    print(f'Size: {output_size} bytes ({output_size / 1024 / 1024:.1f} MB)')

    # Count the modifications made
    m400_count = sum(1 for l in converted if l.strip() == 'M400 ; queue drain'
                     or l.strip() == 'M400 ; queue drain before layer change'
                     or l.strip() == 'M400 ; drain queue after start sequence')
    removed_g92 = sum(1 for l in converted if l.strip().startswith('; [removed]'))
    print(f'M400 commands inserted: {m400_count}')
    print(f'G92 E0 resets removed:  {removed_g92}')
    print()
    print('To upload and print:')
    print(f'  python3 send_to_printer.py  (modify GCODE_FILE to point to {output_file})')


if __name__ == '__main__':
    main()
