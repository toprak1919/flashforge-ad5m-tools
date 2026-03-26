#!/usr/bin/env python3
"""
Probe the FlashForge AD5M for available network services.

Checks:
  - Port 8899: FlashForge TCP protocol (known working)
  - Port 80/8080: HTTP (Moonraker/Fluidd/Mainsail?)
  - Port 7125: Moonraker API (Klipper standard)
  - Port 443: HTTPS
  - Port 990/21: FTP/FTPS
  - Port 22: SSH
  - Port 1883: MQTT
  - Port 5000: OctoPrint
"""

import socket
import sys
import json

PRINTER_IP = "192.168.178.33"

PORTS_TO_CHECK = [
    (21,    "FTP"),
    (22,    "SSH"),
    (80,    "HTTP"),
    (443,   "HTTPS"),
    (990,   "FTPS (implicit)"),
    (1883,  "MQTT"),
    (5000,  "OctoPrint"),
    (7125,  "Moonraker API"),
    (8080,  "HTTP alt / Fluidd"),
    (8443,  "HTTPS alt"),
    (8899,  "FlashForge TCP"),
    (9999,  "FlashForge alt"),
]


def check_port(ip, port, timeout=2):
    """Check if a port is open. Returns (open, banner)."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        result = sock.connect_ex((ip, port))
        if result == 0:
            # Try to grab a banner
            banner = ""
            try:
                sock.settimeout(2)
                data = sock.recv(1024)
                banner = data.decode(errors='replace').strip()[:100]
            except (socket.timeout, OSError):
                pass
            sock.close()
            return True, banner
        sock.close()
        return False, ""
    except (socket.timeout, OSError):
        return False, ""


def check_http(ip, port, path="/"):
    """Try an HTTP GET and return status + first bytes."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(3)
        sock.connect((ip, port))
        request = f"GET {path} HTTP/1.0\r\nHost: {ip}\r\n\r\n"
        sock.sendall(request.encode())
        response = b""
        while True:
            try:
                data = sock.recv(4096)
                if not data:
                    break
                response += data
                if len(response) > 4096:
                    break
            except socket.timeout:
                break
        sock.close()
        return response.decode(errors='replace')[:500]
    except (socket.timeout, OSError, ConnectionRefusedError):
        return None


def check_moonraker(ip, port=7125):
    """Check if Moonraker API is available."""
    resp = check_http(ip, port, "/server/info")
    if resp and "200" in resp[:50]:
        return resp
    return None


def check_flashforge(ip, port=8899):
    """Query FlashForge for printer info."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(5)
        sock.connect((ip, port))

        # Request status
        sock.sendall(b"~M601 S1\r\n")
        import time
        time.sleep(0.5)

        response = b""
        sock.settimeout(2)
        try:
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                response += data
                if b"ok" in response:
                    break
        except socket.timeout:
            pass

        # Get firmware version
        sock.sendall(b"~M115\r\n")
        time.sleep(0.5)
        try:
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                response += data
                if b"ok" in response[-20:]:
                    break
        except socket.timeout:
            pass

        sock.close()
        return response.decode(errors='replace')
    except (socket.timeout, OSError):
        return None


def main():
    ip = sys.argv[1] if len(sys.argv) > 1 else PRINTER_IP
    print(f"Probing FlashForge AD5M at {ip}...")
    print(f"{'=' * 60}")
    print()

    # Port scan
    open_ports = []
    for port, name in PORTS_TO_CHECK:
        is_open, banner = check_port(ip, port)
        status = "OPEN" if is_open else "closed"
        line = f"  Port {port:5d} ({name:20s}): {status}"
        if banner:
            line += f"  banner: {banner[:60]}"
        print(line)
        if is_open:
            open_ports.append((port, name, banner))

    print()
    print(f"Open ports: {len(open_ports)}")
    print()

    # Detailed checks on open ports
    for port, name, _ in open_ports:
        if port in (80, 8080, 443, 8443):
            print(f"--- HTTP check on port {port} ---")
            resp = check_http(ip, port)
            if resp:
                print(f"  Response (first 300 chars):")
                print(f"  {resp[:300]}")
            else:
                print(f"  No HTTP response")
            print()

        if port == 7125:
            print(f"--- Moonraker API check ---")
            resp = check_moonraker(ip, port)
            if resp:
                print(f"  Moonraker response:")
                print(f"  {resp[:300]}")
            else:
                print(f"  Moonraker not responding")
            print()

    # FlashForge protocol check
    print(f"--- FlashForge protocol check (port 8899) ---")
    resp = check_flashforge(ip)
    if resp:
        print(f"  Response:")
        for line in resp.split('\n'):
            if line.strip():
                print(f"    {line.strip()}")
    else:
        print(f"  No response from FlashForge protocol")

    print()
    print("=" * 60)
    print("Recommendations based on scan:")
    print()

    has_moonraker = any(p == 7125 for p, _, _ in open_ports)
    has_http = any(p in (80, 8080) for p, _, _ in open_ports)
    has_ftp = any(p in (21, 990) for p, _, _ in open_ports)
    has_ssh = any(p == 22 for p, _, _ in open_ports)

    if has_moonraker:
        print("  [BEST] Moonraker API detected on port 7125!")
        print("    Use moonraker API for reliable file upload and print:")
        print("    curl -F file=@cable_winder.gcode http://{ip}:7125/server/files/upload")
        print("    curl -X POST http://{ip}:7125/printer/print/start?filename=cable_winder.gcode")
    elif has_http:
        print("  [GOOD] HTTP server detected - may have web upload interface")
    if has_ftp:
        print("  [GOOD] FTP detected - can upload gcode files directly")
    if has_ssh:
        print("  [USEFUL] SSH detected - can access Klipper config directly")
        print("    Try: ssh root@{ip} (default password may be empty or 'root')")
    if not has_moonraker and not has_http and not has_ftp:
        print("  Only FlashForge TCP protocol available.")
        print("  Use convert_for_ad5m.py to format files for SD playback,")
        print("  or stream_print_v2.py for TCP streaming with flow control.")


if __name__ == '__main__':
    main()
