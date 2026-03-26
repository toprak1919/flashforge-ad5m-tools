#!/usr/bin/env python3
"""Send G-code to FlashForge AD5M via network protocol on port 8899."""

import socket
import sys
import os
import time

PRINTER_IP = "192.168.178.33"
PRINTER_PORT = 8899
GCODE_FILE = "/Users/topraktarkandikici/Desktop/untitled folder 31/cable_winder.gcode"
REMOTE_NAME = "cable_winder.gcode"
TIMEOUT = 10
CHUNK_SIZE = 4096


def send_cmd(sock, cmd):
    """Send a command and read the response."""
    sock.sendall((cmd + "\r\n").encode())
    time.sleep(0.3)
    response = b""
    sock.settimeout(TIMEOUT)
    try:
        while True:
            data = sock.recv(4096)
            if not data:
                break
            response += data
            if b"ok" in response or b"Error" in response or b"CMD" in response:
                break
    except socket.timeout:
        pass
    return response.decode(errors="replace").strip()


def main():
    file_size = os.path.getsize(GCODE_FILE)
    print(f"File: {GCODE_FILE}")
    print(f"Size: {file_size} bytes ({file_size / 1024 / 1024:.1f} MB)")
    print(f"Printer: {PRINTER_IP}:{PRINTER_PORT}")
    print()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(TIMEOUT)
    sock.connect((PRINTER_IP, PRINTER_PORT))
    print("Connected to printer.")

    # Step 1: Take control
    resp = send_cmd(sock, "~M601 S1")
    print(f"Control: {resp}")
    if "Error" in resp:
        print("ERROR: Could not take control of printer.")
        sys.exit(1)

    # Step 2: Start file transfer
    resp = send_cmd(sock, f"~M28 {file_size} 0:/user/{REMOTE_NAME}")
    print(f"Transfer init: {resp}")
    if "Error" in resp:
        print("ERROR: Could not initiate transfer.")
        sys.exit(1)

    # Step 3: Send file data
    print("Uploading G-code...")
    sent = 0
    with open(GCODE_FILE, "rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            sock.sendall(chunk)
            sent += len(chunk)
            pct = sent * 100 // file_size
            print(f"\r  Progress: {pct}% ({sent}/{file_size} bytes)", end="", flush=True)
    print()

    # Step 4: End transfer
    time.sleep(1)
    resp = send_cmd(sock, "~M29")
    print(f"Transfer complete: {resp}")

    # Step 5: Select the file
    resp = send_cmd(sock, f"~M23 0:/user/{REMOTE_NAME}")
    print(f"File selected: {resp}")

    # Step 6: Start printing
    resp = send_cmd(sock, "~M24")
    print(f"Print started: {resp}")

    sock.close()
    print("\nDone! Print job sent to FlashForge AD5M.")


if __name__ == "__main__":
    main()
