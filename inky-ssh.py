#!/usr/bin/python3
"""Forward individual terminal keys to INKY over a private local socket."""
import os
import select
import socket
import termios
import tty


def read_key():
    key = os.read(0, 1)
    if key == b'\x1b':
        while len(key) < 32 and select.select([0], [], [], .12)[0]:
            part = os.read(0, 1)
            if not part or part == b'\x1d':
                return b''
            key += part
            if key[1] not in (79, 91) or (len(key) >= 3 and 64 <= key[-1] <= 126):
                break
        if key.startswith(b'\x1bO') and key[-1:] in b'ABCD':
            key = b'\x1b[' + key[-1:]
    elif key and key[0] >= 194:
        size = 2 + (key[0] >= 224) + (key[0] >= 240)
        while len(key) < size and select.select([0], [], [], .5)[0]:
            part = os.read(0, 1)
            if not part or part == b'\x1d':
                return b''
            key += part
    return key


def main():
    if not os.isatty(0):
        raise SystemExit("Attach from a terminal or use ssh -t.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        peer.connect(os.getenv("INKY_SOCKET", "/run/inky-terminal/input.sock"))
        saved = termios.tcgetattr(0)
        print("INKY input attached. Watch the panel. Ctrl+] detaches.", flush=True)
        try:
            tty.setraw(0)
            while True:
                ready = select.select([0, peer], [], [])[0]
                if peer in ready:
                    break
                key = read_key()
                if not key or key == b'\x1d':
                    break
                peer.sendall(key)
        finally:
            termios.tcsetattr(0, termios.TCSADRAIN, saved)
            print("Detached.")


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        raise SystemExit(f"INKY connection error: {exc}")
