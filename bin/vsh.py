#!/usr/bin/python3 -I
import argparse
import errno
import json
import os
from pathlib import Path
import select
import signal
import socket
import sys
import termios
import tty


def register_terminal(owner, child):
    if not owner:
        return
    import dbus
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib/cros-container"))
    import pb

    request = (pb.f_bytes(1, "termina") + pb.f_bytes(2, "penguin") + pb.f_bytes(3, owner)
               + pb.f_varint(4, os.getpid()) + pb.f_varint(5, child))
    try:
        obj = dbus.SystemBus().get_object("org.chromium.VmCicerone", "/org/chromium/VmCicerone", introspect=False)
        dbus.Interface(obj, "org.chromium.VmCicerone").RegisterVshSession(dbus.ByteArray(request), timeout=2)
        return obj
    except dbus.DBusException:
        return


def relay(master):
    def resize(*args):
        termios.tcsetwinsize(master, termios.tcgetwinsize(0))

    previous = termios.tcgetattr(0)
    signal.signal(signal.SIGWINCH, resize)
    try:
        tty.setraw(0)
        while True:
            for source in select.select([master, 0], [], [])[0]:
                chunk = os.read(source, 16384)
                if not chunk:
                    return
                target = 1 if source == master else master
                while chunk:
                    chunk = chunk[os.write(target, chunk):]
    except OSError as exc:
        if exc.errno != errno.EIO:
            raise
    finally:
        signal.signal(signal.SIGWINCH, signal.SIG_DFL)
        termios.tcsetattr(0, termios.TCSAFLUSH, previous)
        os.close(master)


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--vm_name", choices=["termina"])
    parser.add_argument("--target_container", choices=["", "penguin"])
    parser.add_argument("--owner_id")
    parser.add_argument("--container_features")
    parser.add_argument("--cwd", default="")
    parser.add_argument("--user")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    interactive = os.isatty(0) and os.isatty(1)
    request = {"command": command, "cwd": args.cwd, "size": termios.tcgetwinsize(0) if interactive else None}
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection:
        connection.connect("/run/cros-container/terminal/shell")
        socket.send_fds(connection, [json.dumps(request).encode()], [] if interactive else [0, 1, 2])
        if interactive:
            data, descriptors, flags, address = socket.recv_fds(connection, 16, 1)
            if not data.startswith(b"tty:") or not data[4:].isdigit() or len(descriptors) != 1:
                raise RuntimeError("Could not open Debian terminal")
            registration = register_terminal(args.owner_id, int(data[4:]))
            try:
                relay(descriptors[0])
            finally:
                if registration:
                    register_terminal(args.owner_id, 0)
        return int(connection.recv(16) or b"1")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError) as exc:
        sys.exit(f"vsh: {exc}")
