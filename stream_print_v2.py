#!/usr/bin/env python3
"""
Stream G-code to FlashForge AD5M over TCP with proper flow control.

This replaces the batch-with-delay approach. Instead of guessing timing,
it uses the printer's "ok" responses for flow control:

  1. Send a command with ~ prefix
  2. Wait for "ok" (or known response) before sending the next one
  3. Pipeline up to N commands ahead (send N without waiting, then
     wait-one/send-one to keep N in flight)

This is how every working serial/network G-code sender (OctoPrint,
Pronterface, etc.) works. The pipeline depth N controls throughput:
  - N=1: safe but slow (~20 lines/s with network latency)
  - N=4-8: good balance (~80-160 lines/s)
  - N=16: aggressive (~250 lines/s, risks overflow on some firmware)

For the AD5M at 80mm/s with typical 0.5-2mm moves, we need about
40-160 lines/s to keep the motion planner fed. N=8 is the sweet spot.

Usage:
    python3 stream_print_v2.py [gcode_file] [--pipeline N] [--dry-run]
"""

import socket
import time
import sys
import os
import select
import threading
import queue
import argparse


PRINTER_IP = "192.168.178.33"
PRINTER_PORT = 8899
DEFAULT_PIPELINE = 8
RECV_TIMEOUT = 0.05
SOCKET_TIMEOUT = 60


class PrinterConnection:
    """Manages TCP connection to the FlashForge AD5M."""

    def __init__(self, ip, port):
        self.ip = ip
        self.port = port
        self.sock = None
        self.recv_buffer = b""
        self.ok_count = 0
        self.lock = threading.Lock()

    def connect(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.settimeout(SOCKET_TIMEOUT)
        self.sock.connect((self.ip, self.port))
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # Set send buffer to a reasonable size (not too large)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def send_raw(self, data):
        """Send raw bytes. Raises on failure."""
        self.sock.sendall(data)

    def send_command(self, cmd):
        """Send a single ~ prefixed command with CRLF termination."""
        if not cmd.startswith('~'):
            cmd = '~' + cmd
        self.send_raw((cmd + '\r\n').encode())

    def recv_responses(self, timeout=RECV_TIMEOUT):
        """
        Non-blocking receive. Returns list of complete response lines.
        Counts 'ok' responses.
        """
        responses = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            ready = select.select([self.sock], [], [], min(remaining, 0.01))
            if ready[0]:
                try:
                    data = self.sock.recv(8192)
                    if not data:
                        raise ConnectionError("Connection closed by printer")
                    self.recv_buffer += data
                except socket.timeout:
                    break
                except BlockingIOError:
                    break
            else:
                break

        # Parse complete lines from buffer
        while b'\n' in self.recv_buffer:
            line, self.recv_buffer = self.recv_buffer.split(b'\n', 1)
            line_str = line.decode(errors='replace').strip()
            if line_str:
                responses.append(line_str)
                if 'ok' in line_str.lower():
                    self.ok_count += 1

        return responses

    def send_and_wait(self, cmd, timeout=30):
        """Send command and wait for 'ok' response. Returns response text."""
        self.send_command(cmd)
        deadline = time.time() + timeout
        full_response = []
        while time.time() < deadline:
            responses = self.recv_responses(timeout=1.0)
            full_response.extend(responses)
            for r in responses:
                if 'ok' in r.lower():
                    return '\n'.join(full_response)
        return '\n'.join(full_response) if full_response else "(timeout)"


def wait_for_temps(conn, target_nozzle, target_bed):
    """Poll M105 until temperatures are reached."""
    while True:
        time.sleep(3)
        resp = conn.send_and_wait('M105', timeout=5)
        if 'T0:' not in resp:
            continue
        try:
            for line in resp.split('\n'):
                if 'T0:' not in line:
                    continue
                t0 = line.split('T0:')[1].split()[0]
                b0 = line.split('B:')[1].split()[0]
                t_cur = float(t0.split('/')[0])
                b_cur = float(b0.split('/')[0])
                print(f'    Nozzle: {t_cur:.0f}/{target_nozzle}C'
                      f' | Bed: {b_cur:.0f}/{target_bed}C', flush=True)
                if t_cur >= target_nozzle - 3 and b_cur >= target_bed - 2:
                    print('    Temps reached!', flush=True)
                    return
        except (ValueError, IndexError):
            pass


def classify_command(line):
    """
    Classify a G-code command for flow control purposes.
    Returns: 'blocking', 'move', 'fast', or 'skip'
    """
    code = line.split(';')[0].strip().upper()
    if not code:
        return 'skip'

    if code.startswith('M109') or code.startswith('M190'):
        return 'blocking'  # temperature wait
    if code.startswith('G28'):
        return 'blocking'  # homing
    if code.startswith('M400'):
        return 'blocking'  # explicit queue drain
    if code.startswith('G1') or code.startswith('G0'):
        return 'move'
    return 'fast'


def stream_print(gcode_file, pipeline_depth=DEFAULT_PIPELINE, dry_run=False):
    """Main streaming function with pipeline flow control."""

    # Load and pre-process G-code
    with open(gcode_file) as f:
        raw_lines = f.readlines()

    # Strip comments-only lines and blanks for streaming,
    # but keep comment lines that contain metadata (;TYPE:, ;LAYER_CHANGE, etc.)
    lines = []
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        # Skip pure PrusaSlicer config comments at the end
        code = stripped.split(';')[0].strip()
        if code:
            lines.append(code)
        # Keep metadata comments that some firmware uses
        elif stripped.startswith(';TYPE:') or stripped.startswith(';LAYER'):
            continue  # skip these - firmware doesn't need them via TCP

    total = len(lines)
    print(f'G-code file: {gcode_file}')
    print(f'Total commands: {total}')
    print(f'Pipeline depth: {pipeline_depth}')
    print()

    if dry_run:
        print('[DRY RUN] Would send these commands:')
        for i, line in enumerate(lines[:50]):
            print(f'  {i + 1}: ~{line}')
        if total > 50:
            print(f'  ... ({total - 50} more)')
        return

    # Connect
    conn = PrinterConnection(PRINTER_IP, PRINTER_PORT)
    conn.connect()
    print(f'Connected to {PRINTER_IP}:{PRINTER_PORT}', flush=True)

    # Take control
    resp = conn.send_and_wait('M601 S1')
    print(f'Control: {resp}', flush=True)
    if 'Error' in resp:
        print('ERROR: Could not take control. Is the printer idle?')
        conn.close()
        sys.exit(1)

    # Phase 1: Start sequence (blocking commands need individual handling)
    print('\n--- Start sequence ---', flush=True)
    target_nozzle = 210
    target_bed = 55
    phase2_start = 0

    for i, line in enumerate(lines):
        cmd_type = classify_command(line)

        if cmd_type == 'skip':
            continue

        # Extract temperature targets
        upper = line.upper()
        if upper.startswith('M104 S') or upper.startswith('M109 S'):
            try:
                target_nozzle = int(line.split('S')[1].split()[0])
            except (ValueError, IndexError):
                pass
        if upper.startswith('M140 S') or upper.startswith('M190 S'):
            try:
                target_bed = int(line.split('S')[1].split()[0])
            except (ValueError, IndexError):
                pass

        if cmd_type == 'blocking':
            print(f'  [{i + 1}/{total}] ~{line}', flush=True)
            if upper.startswith('M109') or upper.startswith('M190'):
                # Send the temp wait command but don't actually wait for its "ok"
                # since the firmware may not respond until temp is reached
                conn.send_command(line)
                time.sleep(0.5)
                conn.recv_responses(timeout=0.5)
                print(f'    Waiting for temperatures...', flush=True)
                wait_for_temps(conn, target_nozzle, target_bed)
            elif upper.startswith('G28'):
                print(f'    Homing...', flush=True)
                resp = conn.send_and_wait(line, timeout=60)
                print(f'    Homing done.', flush=True)
            else:
                resp = conn.send_and_wait(line, timeout=30)
        elif cmd_type == 'fast':
            resp = conn.send_and_wait(line, timeout=10)
            print(f'  [{i + 1}/{total}] ~{line}', flush=True)
        elif cmd_type == 'move':
            # First move command: transition to phase 2
            phase2_start = i
            break

    # Phase 2: Pipelined streaming of movement commands
    remaining = total - phase2_start
    print(f'\n--- Streaming phase ({remaining} commands) ---', flush=True)
    print(f'    Pipeline depth: {pipeline_depth}', flush=True)

    sent = phase2_start  # next line index to send
    acked = phase2_start  # last line index acknowledged
    in_flight = 0
    start_time = time.time()
    last_progress = -1
    stall_watchdog = time.time()
    STALL_TIMEOUT = 30  # seconds without progress before warning

    # Initial fill of the pipeline
    while in_flight < pipeline_depth and sent < total:
        line = lines[sent]
        cmd_type = classify_command(line)

        if cmd_type == 'skip':
            sent += 1
            acked += 1
            continue

        conn.send_command(line)
        sent += 1
        in_flight += 1

        # For blocking commands in the stream, wait for completion
        if cmd_type == 'blocking':
            resp = ''
            deadline = time.time() + 60
            while time.time() < deadline:
                responses = conn.recv_responses(timeout=1.0)
                for r in responses:
                    if 'ok' in r.lower():
                        in_flight -= 1
                        acked += 1
                        resp = r
                if resp:
                    break

    # Main streaming loop: wait-one / send-one
    while sent < total or in_flight > 0:
        # Receive responses
        responses = conn.recv_responses(timeout=0.1)
        for r in responses:
            if 'ok' in r.lower():
                in_flight -= 1
                acked += 1
                stall_watchdog = time.time()

        # Send more if pipeline has room
        while in_flight < pipeline_depth and sent < total:
            line = lines[sent]
            cmd_type = classify_command(line)

            if cmd_type == 'skip':
                sent += 1
                acked += 1
                continue

            try:
                conn.send_command(line)
            except (BrokenPipeError, ConnectionError, OSError) as e:
                print(f'\n    Connection lost at line {sent}: {e}', flush=True)
                print(f'    Attempting reconnect...', flush=True)
                conn.close()
                time.sleep(3)
                conn.connect()
                resp = conn.send_and_wait('M601 S1')
                in_flight = 0
                # Re-send the failed command
                conn.send_command(line)

            sent += 1
            in_flight += 1

            if cmd_type == 'blocking':
                # Wait for this blocking command to complete before continuing
                deadline = time.time() + 120
                while time.time() < deadline and in_flight > 0:
                    responses = conn.recv_responses(timeout=1.0)
                    for r in responses:
                        if 'ok' in r.lower():
                            in_flight -= 1
                            acked += 1
                            stall_watchdog = time.time()
                break  # Back to outer loop after blocking command

        # Progress reporting
        pct = acked * 100 // total
        if pct != last_progress:
            elapsed = time.time() - start_time
            rate = (acked - phase2_start) / elapsed if elapsed > 0 else 0
            eta = (total - acked) / rate if rate > 0 else 0
            print(f'\r    Progress: {pct}% ({acked}/{total})'
                  f' | {rate:.0f} cmd/s'
                  f' | in-flight: {in_flight}'
                  f' | ETA: {eta / 60:.1f}min',
                  end='', flush=True)
            last_progress = pct

        # Stall detection
        if time.time() - stall_watchdog > STALL_TIMEOUT and in_flight > 0:
            print(f'\n    WARNING: No response for {STALL_TIMEOUT}s'
                  f' ({in_flight} commands in flight)', flush=True)
            # Try to prod the printer
            conn.recv_responses(timeout=2.0)
            stall_watchdog = time.time()

        # Small yield to prevent busy-spin
        if in_flight >= pipeline_depth:
            time.sleep(0.005)

    elapsed = time.time() - start_time
    effective_rate = (total - phase2_start) / elapsed if elapsed > 0 else 0
    print(f'\n\nDone! Streamed {total} commands in {elapsed / 60:.1f} minutes'
          f' ({effective_rate:.0f} cmd/s effective)', flush=True)

    # Release control
    conn.send_and_wait('M602', timeout=5)
    conn.close()


def main():
    parser = argparse.ArgumentParser(
        description='Stream G-code to FlashForge AD5M with flow control')
    parser.add_argument('gcode_file', nargs='?',
                        default=os.path.join(
                            os.path.dirname(os.path.abspath(__file__)),
                            'cable_winder_clean.gcode'),
                        help='Path to G-code file')
    parser.add_argument('--pipeline', '-p', type=int,
                        default=DEFAULT_PIPELINE,
                        help=f'Pipeline depth (default: {DEFAULT_PIPELINE})')
    parser.add_argument('--dry-run', '-n', action='store_true',
                        help='Show what would be sent without connecting')
    args = parser.parse_args()

    if not os.path.exists(args.gcode_file):
        print(f'Error: file not found: {args.gcode_file}')
        sys.exit(1)

    stream_print(args.gcode_file, args.pipeline, args.dry_run)


if __name__ == '__main__':
    main()
