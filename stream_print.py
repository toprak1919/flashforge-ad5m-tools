#!/usr/bin/env python3
"""
Stream G-code to FlashForge Adventurer 5M over TCP with adaptive flow control.

Strategy:
  - The printer consumes G1 moves at ~16-20 lines/s (80mm/s, ~5mm avg move).
  - Combined TCP send buffer + printer receive buffer ~ 160KB (from overflow data).
  - We use a small TCP send buffer (32KB) so sendall() blocks EARLY when the
    printer can't keep up, rather than buffering 160KB and then crashing.
  - We send lines individually and measure how long sendall() takes.
    If it takes >50ms, the kernel buffer is full = printer is behind = slow down.
    If it takes <5ms, the buffer is draining fine = safe to send more.
  - This gives us TRUE flow control without needing ACKs from silent G1 commands.

Key insight: sendall() on a blocking socket will block when the kernel TCP send
buffer is full. By keeping SO_SNDBUF small (32KB), we get early backpressure.
The blocking duration of sendall() IS our flow control signal.
"""

import socket
import time
import select
import sys
import os

PRINTER_IP = "192.168.178.33"
PRINTER_PORT = 8899
GCODE_FILE = "/Users/topraktarkandikici/Desktop/untitled folder 31/cable_winder_clean.gcode"

# --- Tuning parameters ---
TCP_SNDBUF = 32768       # 32KB send buffer -- small enough to get early backpressure
SEND_TIMEOUT = 60        # seconds before we consider the connection dead
BATCH_SIZE = 5           # lines per micro-batch (keeps overhead low, backpressure responsive)
MIN_DELAY = 0.005        # 5ms  -- minimum inter-batch pause (floor)
MAX_DELAY = 0.500        # 500ms -- maximum inter-batch pause (ceiling)
TARGET_SEND_MS = 10      # if sendall() takes longer than this, we're pushing too fast
RECONNECT_DELAY = 3      # seconds to wait before reconnect attempt
MAX_RECONNECT = 10       # max consecutive reconnect attempts


def send_and_wait(sock, cmd, timeout=30):
    """Send a command and wait for 'ok' response."""
    sock.setblocking(True)
    sock.settimeout(timeout)
    sock.sendall((cmd + "\r\n").encode())
    deadline = time.time() + timeout
    resp = b""
    while time.time() < deadline:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        ready = select.select([sock], [], [], min(remaining, 1.0))
        if ready[0]:
            data = sock.recv(4096)
            if data:
                resp += data
                if b"ok" in resp:
                    return resp.decode(errors="replace").strip()
            else:
                break
    return resp.decode(errors="replace").strip()


def drain_rx(sock):
    """Non-blocking drain of any pending receive data."""
    drained = b""
    sock.setblocking(False)
    try:
        while True:
            data = sock.recv(8192)
            if not data:
                break
            drained += data
    except (BlockingIOError, OSError):
        pass
    finally:
        sock.setblocking(True)
    return drained


def wait_for_temp(sock, target_nozzle, target_bed):
    """Poll M105 until both nozzle and bed temperatures are reached."""
    while True:
        time.sleep(3)
        resp = send_and_wait(sock, "~M105", timeout=5)
        if "T0:" not in resp:
            continue
        for line in resp.split("\n"):
            if "T0:" not in line:
                continue
            try:
                t0_part = line.split("T0:")[1].split()[0]
                b_part = line.split("B:")[1].split()[0]
                t_cur = float(t0_part.split("/")[0])
                b_cur = float(b_part.split("/")[0])
                print(
                    f"    Nozzle: {t_cur:.0f}/{target_nozzle}C | "
                    f"Bed: {b_cur:.0f}/{target_bed}C",
                    flush=True,
                )
                if t_cur >= target_nozzle - 3 and b_cur >= target_bed - 2:
                    print("    Temps reached!", flush=True)
                    return
            except (ValueError, IndexError):
                pass


def connect_printer():
    """Create and configure a new socket connection to the printer."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    # Small send buffer = early backpressure signal from kernel
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, TCP_SNDBUF)

    # Disable Nagle -- we want each sendall() to go out immediately,
    # not coalesce with the next one. This makes our timing measurements
    # of sendall() accurate.
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    sock.settimeout(SEND_TIMEOUT)
    sock.connect((PRINTER_IP, PRINTER_PORT))

    # Verify the actual buffer size the kernel gave us
    actual_sndbuf = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
    print(f"  Socket SO_SNDBUF: requested {TCP_SNDBUF}, got {actual_sndbuf}", flush=True)

    return sock


def reconnect_and_resume(attempt=0):
    """Reconnect to the printer and re-take control."""
    if attempt >= MAX_RECONNECT:
        print(f"\nFATAL: Failed to reconnect after {MAX_RECONNECT} attempts.", flush=True)
        sys.exit(1)

    print(f"\n  Reconnect attempt {attempt + 1}/{MAX_RECONNECT}...", flush=True)
    time.sleep(RECONNECT_DELAY)

    try:
        sock = connect_printer()
        resp = send_and_wait(sock, "~M601 S1", timeout=10)
        print(f"  Reconnected, control: {resp}", flush=True)
        return sock
    except (OSError, socket.timeout) as e:
        print(f"  Reconnect failed: {e}", flush=True)
        return reconnect_and_resume(attempt + 1)


def main():
    # Load G-code
    with open(GCODE_FILE) as f:
        lines = [l.strip() for l in f if l.strip()]

    total = len(lines)
    file_bytes = sum(len(l) for l in lines)
    print(f"G-code: {total} lines, {file_bytes / 1024 / 1024:.1f} MB")
    print(f"Printer: {PRINTER_IP}:{PRINTER_PORT}")
    print(flush=True)

    # Connect
    print("Connecting...", flush=True)
    sock = connect_printer()
    print("Connected.", flush=True)

    # Take control
    resp = send_and_wait(sock, "~M601 S1")
    print(f"Control: {resp}", flush=True)

    # =========================================================================
    # Phase 1: Setup commands -- send with ACK waiting
    # =========================================================================
    print("\n--- Phase 1: Setup sequence ---", flush=True)
    i = 0
    target_nozzle = 210
    target_bed = 55

    while i < total:
        line = lines[i]

        # Bed temp
        if line.startswith("M140 S"):
            try:
                target_bed = int(line.split("S")[1].split()[0])
            except ValueError:
                pass
            send_and_wait(sock, f"~{line}", timeout=5)
            print(f"  Bed target: {target_bed}C", flush=True)
            i += 1
            continue

        # Nozzle temp
        if line.startswith("M104 S"):
            try:
                target_nozzle = int(line.split("S")[1].split()[0])
            except ValueError:
                pass
            send_and_wait(sock, f"~{line}", timeout=5)
            print(f"  Nozzle target: {target_nozzle}C", flush=True)
            i += 1
            continue

        # Wait-for-temp
        if line.startswith(("M190", "M109")):
            print("  Waiting for temperatures...", flush=True)
            send_and_wait(sock, f"~{line}", timeout=5)
            wait_for_temp(sock, target_nozzle, target_bed)
            i += 1
            # Skip consecutive M109/M190
            while i < total and lines[i].startswith(("M109", "M190")):
                send_and_wait(sock, f"~{lines[i]}", timeout=5)
                i += 1
            continue

        # Homing
        if line.startswith("G28"):
            print("  Homing...", flush=True)
            send_and_wait(sock, f"~{line}", timeout=60)
            print("  Homing done.", flush=True)
            i += 1
            continue

        # Once we hit the first G1 move in the body (past the purge/prime lines),
        # switch to streaming. We detect this by looking for G1 moves that come
        # AFTER G92 E0 + M106 (the end of the start sequence).
        # For safety, start streaming after line 18 (past the purge line at X100).
        if i >= 18 and line.startswith("G1"):
            break

        # Other setup: G92, G21, G90, M82, M106, purge G1 lines, etc.
        resp = send_and_wait(sock, f"~{line}", timeout=10)
        i += 1

    # =========================================================================
    # Phase 2: Adaptive streaming of print moves
    # =========================================================================
    stream_start_line = i
    stream_lines = total - i
    print(f"\n--- Phase 2: Streaming {stream_lines} print lines ---", flush=True)
    print(f"  Batch size: {BATCH_SIZE} lines", flush=True)
    print(f"  Adaptive delay: {MIN_DELAY*1000:.0f}ms - {MAX_DELAY*1000:.0f}ms", flush=True)
    print(flush=True)

    sock.setblocking(True)
    sock.settimeout(SEND_TIMEOUT)

    # Adaptive state
    current_delay = 0.050   # start conservative at 50ms between batches
    last_pct = -1
    print_start = time.time()
    send_times = []         # rolling window of sendall() durations
    window_size = 20        # how many send times to average

    # Stats
    total_bytes_sent = 0
    overflow_count = 0
    reconnect_count = 0

    while i < total:
        line = lines[i]

        # --- Non-G1 commands during print (M106/M107 fan, G92 E0 resets, etc.) ---
        # These need ACK-based handling, not blind streaming.
        if not line.startswith("G1"):
            try:
                drain_rx(sock)
                sock.settimeout(SEND_TIMEOUT)
                resp = send_and_wait(sock, f"~{line}", timeout=10)
                i += 1
                # After a non-G1 command, briefly pause to let printer settle
                time.sleep(0.1)
                continue
            except (BrokenPipeError, TimeoutError, ConnectionResetError, OSError) as e:
                print(f"\n  Connection lost at line {i} (non-G1): {e}", flush=True)
                try:
                    sock.close()
                except OSError:
                    pass
                reconnect_count += 1
                sock = reconnect_and_resume()
                continue

        # --- Build micro-batch of G1 lines ---
        batch_end = i
        batch_data = bytearray()
        while batch_end < total and batch_end - i < BATCH_SIZE:
            l = lines[batch_end]
            if not l.startswith("G1"):
                break  # stop batch at non-G1 boundary
            batch_data.extend(f"~{l}\r\n".encode())
            batch_end += 1

        if batch_end == i:
            # Edge case: no G1 lines collected (shouldn't happen, but safety)
            i += 1
            continue

        # --- Send the batch, measuring how long sendall() takes ---
        try:
            sock.settimeout(SEND_TIMEOUT)
            t0 = time.monotonic()
            sock.sendall(bytes(batch_data))
            send_dur = time.monotonic() - t0
        except (BrokenPipeError, TimeoutError, ConnectionResetError, OSError) as e:
            print(f"\n  Connection lost at line {i}: {e}", flush=True)
            overflow_count += 1
            try:
                sock.close()
            except OSError:
                pass
            reconnect_count += 1
            sock = reconnect_and_resume()
            # After reconnect, re-try from same line
            continue

        lines_sent = batch_end - i
        total_bytes_sent += len(batch_data)
        i = batch_end

        # --- Adaptive delay based on sendall() blocking time ---
        # sendall() blocks when the kernel send buffer is full.
        # Longer blocking = printer can't keep up = slow down.
        send_ms = send_dur * 1000
        send_times.append(send_ms)
        if len(send_times) > window_size:
            send_times.pop(0)

        avg_send_ms = sum(send_times) / len(send_times)

        if avg_send_ms > TARGET_SEND_MS:
            # Buffer is backing up -- increase delay (slow down)
            current_delay = min(current_delay * 1.3, MAX_DELAY)
        elif avg_send_ms < TARGET_SEND_MS * 0.3:
            # Buffer is draining fast -- decrease delay (speed up)
            current_delay = max(current_delay * 0.85, MIN_DELAY)
        # else: in the sweet spot, hold steady

        # --- Inter-batch pause ---
        time.sleep(current_delay)

        # --- Drain any printer responses (don't let rx buffer fill up either) ---
        drain_rx(sock)

        # --- Progress reporting ---
        pct = i * 100 // total
        if pct != last_pct or i >= total:
            elapsed = time.time() - print_start
            lines_done = i - stream_start_line
            rate = lines_done / elapsed if elapsed > 0 else 0
            remaining = total - i
            eta = remaining / rate if rate > 0 else 0
            print(
                f"\r  {pct}% ({i}/{total}) | "
                f"{rate:.0f} ln/s | "
                f"delay:{current_delay*1000:.0f}ms | "
                f"send:{avg_send_ms:.1f}ms | "
                f"ETA:{eta/60:.1f}m   ",
                end="",
                flush=True,
            )
            last_pct = pct

    # =========================================================================
    # Done
    # =========================================================================
    elapsed = time.time() - print_start
    print(f"\n\n--- Complete ---", flush=True)
    print(f"  Lines streamed: {total}", flush=True)
    print(f"  Bytes sent: {total_bytes_sent / 1024 / 1024:.1f} MB", flush=True)
    print(f"  Time: {elapsed / 60:.1f} minutes", flush=True)
    print(f"  Avg rate: {(total - stream_start_line) / elapsed:.0f} lines/s", flush=True)
    print(f"  Reconnects: {reconnect_count}", flush=True)

    # Let the last commands execute before closing
    time.sleep(2)
    try:
        sock.close()
    except OSError:
        pass

    print("Socket closed.", flush=True)


if __name__ == "__main__":
    main()
