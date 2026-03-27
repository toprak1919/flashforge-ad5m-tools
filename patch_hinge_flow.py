#!/usr/bin/env python3
"""
Post-process G-code to reduce flow rate around the print-in-place hinge zone.
This prevents the hinge gap from fusing shut during printing.

The hinge zone is identified from STL analysis as the narrow connection
between the two halves of the cable winder.
"""

import sys
import os

# Hinge zone in G-code coordinates (center-origin)
# STL hinge at X≈-55, converted: X≈-17 (±10mm zone)
HINGE_X_MIN = -27
HINGE_X_MAX = -7
FLOW_MULTIPLIER = 0.85  # 85% flow in hinge zone (15% reduction)
HINGE_TEMP = 190  # Lower temp in hinge zone to reduce ooze


def patch_gcode(input_file, output_file):
    with open(input_file) as f:
        lines = f.readlines()

    output = []
    current_x = 0
    was_in_hinge = False
    patches_applied = 0
    temp_switches = 0
    normal_temp = 200  # detect from gcode

    # Detect normal print temp from file
    for line in lines:
        s = line.strip()
        if s.startswith('M104 S') or s.startswith('M109 S'):
            try:
                t = int(s.split('S')[1].split()[0])
                if t > 150:
                    normal_temp = t
                    break
            except:
                pass

    for line in lines:
        stripped = line.strip()

        if not stripped or stripped.startswith(';'):
            output.append(stripped)
            continue

        if stripped.startswith('G1') or stripped.startswith('G0'):
            parts = stripped.split()
            new_parts = []
            has_e = False
            e_idx = -1

            for j, p in enumerate(parts):
                if p.startswith('X'):
                    try:
                        current_x = float(p[1:])
                    except ValueError:
                        pass
                if p.startswith('E'):
                    has_e = True
                    e_idx = j
                new_parts.append(p)

            in_hinge = HINGE_X_MIN <= current_x <= HINGE_X_MAX

            # Insert temp change on zone transitions
            if in_hinge and not was_in_hinge:
                output.append(f'M104 S{HINGE_TEMP} ; hinge zone - lower temp')
                temp_switches += 1
            elif not in_hinge and was_in_hinge:
                output.append(f'M104 S{normal_temp} ; exit hinge zone - restore temp')
                temp_switches += 1
            was_in_hinge = in_hinge

            # Reduce E value if in hinge zone
            if in_hinge and has_e and e_idx >= 0:
                try:
                    e_val = float(new_parts[e_idx][1:])
                    new_e = e_val * FLOW_MULTIPLIER
                    new_parts[e_idx] = f"E{new_e:.5f}"
                    patches_applied += 1
                except ValueError:
                    pass

            output.append(' '.join(new_parts))
        else:
            output.append(stripped)

    with open(output_file, 'w', newline='\n') as f:
        for line in output:
            f.write(line + '\n')

    return patches_applied, temp_switches


def main():
    input_file = "/Users/topraktarkandikici/Desktop/untitled folder 31/cable_winder_clean_ad5m.gcode"
    output_file = "/Users/topraktarkandikici/Desktop/untitled folder 31/cable_winder_hinge_patched.gcode"

    if len(sys.argv) >= 2:
        input_file = sys.argv[1]
    if len(sys.argv) >= 3:
        output_file = sys.argv[2]

    print(f"Input:  {input_file}")
    print(f"Output: {output_file}")
    print(f"Hinge zone: X = {HINGE_X_MIN} to {HINGE_X_MAX}")
    print(f"Flow in hinge: {FLOW_MULTIPLIER * 100:.0f}%")
    print()

    patches, temp_switches = patch_gcode(input_file, output_file)

    size = os.path.getsize(output_file)
    print(f"Patched {patches} extrusion moves in hinge zone (85% flow)")
    print(f"Temperature switches: {temp_switches} (190C in hinge, normal elsewhere)")
    print(f"Output: {size} bytes ({size / 1024 / 1024:.1f} MB)")


if __name__ == "__main__":
    main()
