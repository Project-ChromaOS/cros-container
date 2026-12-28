from contextlib import contextmanager
import os
from pathlib import Path
import pwd
import socket
import stat
import struct
import subprocess


LOCAL_CID = 1
SOCK_DIAG = 4
SOCK_DIAG_BY_FAMILY = 20
ESTABLISHED = 1
HEADER = struct.Struct("=IHHII")
VSOCK = struct.Struct("=4B7I")


def valid_path(path):
    return "\0" not in path and (not path or all(part not in ("", ".", "..") for part in path.split("/")))


@contextmanager
def pinned(path):
    flags = os.O_PATH | os.O_NOFOLLOW
    parts = Path(path).relative_to("/").parts
    if ".." in parts:
        raise ValueError("Expected an absolute local path")
    descriptor = os.open("/", flags)
    try:
        for component in parts:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        mode = os.fstat(descriptor).st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise ValueError("Expected a local file or directory, not a link or device")
        yield descriptor
    finally:
        os.close(descriptor)


class FolderWatch:
    def __init__(self, path, notify):
        import ctypes
        from gi.repository import GLib

        self.notify = notify
        libc = ctypes.CDLL(None, use_errno=True)
        self.descriptor = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.descriptor < 0:
            raise OSError(ctypes.get_errno(), "Cannot start file watch")
        try:
            with pinned(path) as directory:
                source = f"/proc/self/fd/{directory}".encode()
                if libc.inotify_add_watch(self.descriptor, source, 0x01000fcc) < 0:
                    raise OSError(ctypes.get_errno(), "Cannot watch directory")
            self.watch = GLib.io_add_watch(self.descriptor, GLib.PRIORITY_DEFAULT, GLib.IO_IN, self.changed)
        except Exception:
            os.close(self.descriptor)
            raise

    def changed(self, descriptor, condition):
        if os.read(self.descriptor, 65536):
            self.notify()
        return True

    def close(self):
        from gi.repository import GLib

        GLib.source_remove(self.watch)
        os.close(self.descriptor)


def peer_inode(local, remote):
    request = struct.pack("=BBH5I", socket.AF_VSOCK, 0, 0, 1 << ESTABLISHED, 0, 0, 0, 0)
    header = HEADER.pack(HEADER.size + len(request), SOCK_DIAG_BY_FAMILY, 0x301, 1, 0)
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, SOCK_DIAG) as diag:
        diag.settimeout(0.5)
        diag.sendto(header + request, (0, 0))
        while True:
            data, sender = diag.recvfrom(65536)
            if sender[0] != 0:
                return None
            offset = 0
            while offset + HEADER.size <= len(data):
                size, kind, flags, seq, pid = HEADER.unpack_from(data, offset)
                if kind != SOCK_DIAG_BY_FAMILY or size < HEADER.size + VSOCK.size or offset + size > len(data):
                    return None
                info = VSOCK.unpack_from(data, offset + HEADER.size)
                if (info[:3] == (socket.AF_VSOCK, socket.SOCK_STREAM, ESTABLISHED)
                        and info[4] in (remote[0], socket.VMADDR_CID_ANY)
                        and info[5] == remote[1] and info[6:8] == local):
                    return info[8]
                offset += (size + 3) & ~3


def is_sshfs(connection):
    remote = connection.getpeername()
    local = connection.getsockname()
    if remote[0] != LOCAL_CID or local[0] != LOCAL_CID:
        return False
    inode = peer_inode(local, remote)
    if not inode:
        return False
    uid = pwd.getpwnam("fuse-sshfs").pw_uid
    for process in Path("/proc").glob("[0-9]*"):
        try:
            if process.stat().st_uid != uid or not (process / "exe").samefile("/usr/bin/sshfs"):
                continue
            if any(os.readlink(entry) == f"socket:[{inode}]" for entry in (process / "fd").iterdir()):
                return True
        except OSError:
            continue
    return False


class LinuxFiles:
    def __init__(self, command):
        from gi.repository import GLib

        self.command = command
        self.listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        self.listener.bind((LOCAL_CID, socket.VMADDR_PORT_ANY))
        self.listener.listen(4)
        self.listener.setblocking(False)
        self.port = self.listener.getsockname()[1]
        self.watch = GLib.io_add_watch(self.listener.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN, self.accept)

    def accept(self, descriptor, condition):
        try:
            with self.listener.accept()[0] as connection:
                if is_sshfs(connection):
                    connection.setblocking(True)
                    subprocess.Popen(self.command(["/run/cros/sftp-server"]), stdin=connection,
                                     stdout=connection, start_new_session=True)
                else:
                    print("Linux files: refused unverified client", flush=True)
        except (OSError, KeyError, RuntimeError) as exc:
            print(f"Linux files: {exc}", flush=True)
        return True

    def close(self):
        from gi.repository import GLib

        GLib.source_remove(self.watch)
        self.listener.close()
