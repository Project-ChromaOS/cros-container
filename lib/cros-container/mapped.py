import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass

from container_mgr import ContainerManager, DEFAULT_USER, ROOT_MNT, ROOT_SRC
from files import FolderWatch, LOCAL_CID, LinuxFiles, pinned, valid_path

LIB = Path(__file__).resolve().parent
ROOT = Path(ROOT_SRC)
RUNTIME = Path("/run/cros-container")
TERMINAL = RUNTIME / "terminal/shell"
PID = RUNTIME / "anchor.pid"
SHARED = RUNTIME / "shared"
ROOT_UID = 3000000
GUEST_USER = 1000
PROGRAMS = ("bash", "python3", "dbus-daemon", "sudo", "apt-get", "umount", "setpriv")
DESKTOP_TIMEOUT = 15
USB_GRANT_LEASE = 0x40045524
USB_REVOKE_LEASE = 0x5525


def mapped_devices():
    """Select only the render node and supplementary groups declared by the image."""
    config = LIB / "mapped-devices.json"
    if not config.exists():
        return "", []
    spec = json.loads(config.read_text())
    if not isinstance(spec, dict) or set(spec) - {"render_node", "groups"}:
        raise ValueError("Invalid mapped device policy")
    node = spec.get("render_node", "")
    if not isinstance(node, str) or (node and not re.fullmatch(r"renderD[0-9]+", node)):
        raise ValueError("Invalid DRM render node")
    groups = spec.get("groups", [])
    if (not isinstance(groups, list) or len(groups) > 32 or
            any(type(g) is not int or not 0 < g < GUEST_USER for g in groups) or
            len(groups) != len(set(groups))):
        raise ValueError("Invalid mapped device groups")
    return node, sorted(groups)


def namespace_maps(groups):
    # All IDs except the desktop user and explicitly shared groups are shifted.
    options = []
    for kind, direct in (("users", [GUEST_USER]), ("groups", [*groups, GUEST_USER])):
        start = 0
        for gid in direct:
            if gid > start:
                options.append(f"--map-{kind}={start}:{ROOT_UID + start}:{gid - start}")
            options.append(f"--map-{kind}={gid}:{gid}:1")
            start = gid + 1
        options.append(f"--map-{kind}={start}:{ROOT_UID + start}:{65536 - start}")
    return [*options, "--setuid=0", "--setgid=0"]


@dataclass
class UsbShare:
    source: Path
    node: Path
    fd: int
    vendor: int
    product: int
    lease: int | None = None


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def valid_username(name):
    return bool(re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", name))


def ready(root):
    return (root.is_dir() and not root.is_symlink() and root.stat().st_uid == ROOT_UID
            and (root / ".cros-mapped").is_file()
            and all((root / "usr/bin" / name).is_file() for name in PROGRAMS))


def users():
    with pinned(ROOT / "etc/passwd") as descriptor:
        with open(f"/proc/self/fd/{descriptor}", encoding="utf-8") as accounts:
            for line in accounts:
                fields = line.rstrip().split(":")
                if len(fields) == 7:
                    yield fields[0], fields[2]


class MappedContainerManager(ContainerManager):
    desktop_root = ROOT_SRC
    cid = LOCAL_CID

    def __init__(self):
        self.process = None
        self.files = None
        self.desktop_cache = None
        self.watches = {}
        self.username = DEFAULT_USER
        if ready(ROOT):
            try:
                self.username = next((name for name, uid in users() if uid == "1000" and valid_username(name)), DEFAULT_USER)
            except (ValueError, OSError):
                pass
        self.shares = {}
        self.capture_allowed = False
        self.capture_active = False
        self.usb = {}

    def is_installed(self):
        return ready(ROOT)

    def bootstrap_rootfs(self, tarball_path=None, progress_cb=None):
        def report(pct, message):
            if progress_cb:
                progress_cb(pct, message)

        ROOT.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (ROOT.parent / ".install.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if self.is_installed():
                report(100, "Debian 13 already installed")
                return
            if ROOT.exists() or ROOT.is_symlink():
                raise RuntimeError("Existing Debian data needs manual recovery; not replacing it")
            if shutil.disk_usage(ROOT.parent).free < 1536 * 1024**2:
                raise RuntimeError("At least 1.5 GiB of free space is required for Debian")
            archive = Path(tarball_path) if tarball_path else LIB / "debian13-arm64.tar.zst"
            expected = (LIB / "mapped.conf").read_text().strip()
            report(5, "Verifying local Debian 13 image")
            with archive.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                    raise RuntimeError("Invalid Debian image checksum")
                source.seek(0)
                report(25, "Extracting Debian 13")
                with tempfile.TemporaryDirectory(prefix=".install-", dir=ROOT.parent) as stage:
                    root = Path(stage)
                    os.chown(root, ROOT_UID, ROOT_UID)
                    run("unshare", *namespace_maps(mapped_devices()[1]), "tar", "--zstd", "--numeric-owner", "-xpf", "-",
                        cwd=root, stdin=source, timeout=240)
                    report(85, "Configuring Debian 13")
                    for directory in (".old_root", "mnt/chromeos"):
                        (root / directory).mkdir(exist_ok=True)
                        os.chown(root / directory, ROOT_UID, ROOT_UID)
                    settings = {
                        "etc/resolv.conf": "",
                        "etc/hostname": "penguin\n",
                        "etc/hosts": "127.0.0.1 localhost\n127.0.1.1 penguin\n::1 localhost ip6-localhost\n",
                        "etc/machine-id": secrets.token_hex(16) + "\n",
                        ".cros-mapped": expected + "\n",
                    }
                    for path, content in settings.items():
                        target = root / path
                        target.unlink(missing_ok=True)
                        target.write_text(content)
                        target.chmod(0o644)
                        os.chown(target, ROOT_UID, ROOT_UID)
                    self._install_guest_helpers(stage)
                    os.chown(root / "usr/local/bin/xwayland-run", ROOT_UID, ROOT_UID)
                    if not ready(root):
                        raise RuntimeError("Missing Debian programs")
                    root.rename(ROOT)
        report(100, "Debian 13 ready")

    def ensure_user(self, username):
        if not self.is_installed():
            raise RuntimeError("No Debian container installed")
        accounts = dict(users())
        for name, uid in accounts.items():
            if uid == "1000":
                if not valid_username(name):
                    raise ValueError("Invalid existing Debian user")
                self.username = name
                return name
        if not valid_username(username):
            raise ValueError("Invalid Linux username")
        if username in accounts:
            raise ValueError("Linux username already reserved")
        self.username = username
        return username

    def retire(self):
        if self.is_running():
            raise RuntimeError("Stop Linux before removal")
        if self.is_installed():
            ROOT.rename(ROOT.with_name("removed-" + secrets.token_hex(8)))
        self.username = DEFAULT_USER

    def refresh_resolver(self):
        try:
            data = Path("/etc/resolv.conf").read_bytes()
        except FileNotFoundError:
            data = b""
        resolver = RUNTIME / "resolv.conf"
        if not resolver.exists() or data != resolver.read_bytes():
            resolver.write_bytes(data)
            resolver.chmod(0o644)

    @staticmethod
    def _anchor(pid):
        try:
            proc = Path("/proc") / str(pid)
            return (pid > 1 and proc.stat().st_uid == ROOT_UID and (proc / "root").samefile(ROOT)
                    and (proc / "cmdline").read_bytes().split(b"\0")[2:3] == [b"/run/cros/session.py"])
        except OSError:
            return False

    def get_anchor_pid(self):
        try:
            pid = int(PID.read_text())
            if self._anchor(pid):
                return pid
        except (OSError, ValueError):
            pass
        return 0

    def _prepare_runtime(self):
        for directory in (RUNTIME, Path(ROOT_MNT), RUNTIME / "work", RUNTIME / "root", SHARED, TERMINAL.parent):
            directory.mkdir(mode=0o755, exist_ok=True)
            if directory != SHARED:
                directory.chmod(0o755)
        os.chown(TERMINAL.parent, ROOT_UID, ROOT_UID)
        TERMINAL.unlink(missing_ok=True)
        self.refresh_resolver()
        if not self._is_mountpoint(SHARED):
            run("mount", "-t", "tmpfs", "-o", "mode=750,gid=1000,nodev,nosuid,noexec", "tmpfs", SHARED)
            run("mount", "--make-shared", SHARED)

    def _usb_root(self):
        root = RUNTIME / "usb"
        root.mkdir(exist_ok=True)
        if not self._is_mountpoint(root):
            run("mount", "-t", "tmpfs", "-o", "mode=755,nosuid,noexec,size=1m", "tmpfs", root)
        return root

    def attach_usb(self, fd, bus, vendor, product):
        # The request's port is a physical port, not the usbfs device address.
        # Derive the address from Chrome's open file and check its live descriptor.
        info = os.fstat(fd)
        if (not stat.S_ISCHR(info.st_mode) or os.major(info.st_rdev) != 189
                or (fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE) != os.O_RDWR):
            raise ValueError("Expected a writable usbfs descriptor")
        index, offset = divmod(os.minor(info.st_rdev), 128)
        address = offset + 1
        relative = Path(f"{bus:03d}/{address:03d}")
        if not 1 <= bus <= 255 or bus != index + 1 or not 2 <= address <= 127:
            raise ValueError("Invalid USB bus or address")
        if not os.path.samestat(info, (Path("/dev/bus/usb") / relative).stat()):
            raise ValueError("USB device was replaced")
        desc = os.pread(fd, 18, 0)
        if (len(desc) != 18 or desc[:2] != bytes([18, 1]) or desc[4] == 9
                or struct.unpack_from("<HH", desc, 8) != (vendor, product)):
            raise ValueError("USB descriptor mismatch or hub")
        self.reap_usb()
        # Keep the physical bus/address to match libusb's sysfs enumeration.
        # Each grant has a new node inode, even when that address is reused.
        node = RUNTIME / "usb" / relative
        for port, share in self.usb.items():
            if share.node == node:
                return port
        if not Path("/dev/usbfs-lease").is_char_device():
            raise ValueError("Revocable USB sharing requires kernel support for USBFS leases")
        port = next((p for p in range(1, 256) if p not in self.usb), None)
        if port is None:
            raise ValueError("No available guest USB port")
        # Concierge owns the port. Only Cicerone's subsequent grant to
        # penguin should make this VM device visible inside the container.
        self.usb[port] = UsbShare(Path("/dev/bus/usb") / relative, node, os.dup(fd), vendor, product)
        return port

    def share_usb(self, port, enabled):
        if port not in self.usb:
            raise ValueError("No such USB port")
        share = self.usb[port]
        if not enabled:
            lease, share.lease = share.lease, None
            try:
                if lease is not None:
                    try:
                        fcntl.ioctl(lease, USB_REVOKE_LEASE)
                    finally:
                        os.close(lease)
            finally:
                share.node.unlink(missing_ok=True)
            return
        if not os.path.samestat(os.fstat(share.fd), share.source.stat()):
            raise ValueError("USB device was replaced")
        if share.lease is not None:
            return
        endpoint = Path("/dev/usbfs-lease")
        if not endpoint.is_char_device():
            raise ValueError("Revocable USB sharing requires kernel support for USBFS leases")
        self._usb_root()
        share.node.parent.mkdir(exist_ok=True)
        share.node.unlink(missing_ok=True)
        os.mknod(share.node, stat.S_IFCHR | 0o600, endpoint.stat().st_rdev)
        try:
            alias = os.open(share.node, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                # Only the mutable-buffer form returns the syscall result (the lease fd).
                share.lease = fcntl.ioctl(share.fd, USB_GRANT_LEASE, bytearray(struct.pack("=I", alias)), True)
            finally:
                os.close(alias)
            os.chown(share.node, 1000, 1000)
        except Exception:
            self.share_usb(port, False)
            raise

    def detach_usb(self, port):
        if port not in self.usb:
            raise ValueError("No such USB port")
        try:
            self.share_usb(port, False)
        finally:
            os.close(self.usb.pop(port).fd)

    def reap_usb(self):
        if self.usb:
            poll = select.poll()
            ports = {}
            for port, share in self.usb.items():
                poll.register(share.fd, select.POLLHUP | select.POLLERR)
                ports[share.fd] = port
            for fd, _ in poll.poll(0):
                self.detach_usb(ports[fd])
        return True

    def start(self, disable_capture=False):
        pid = self.get_anchor_pid()
        if pid:
            if disable_capture and self.capture_active:
                raise RuntimeError("Restart Linux to revoke the microphone socket")
            self.refresh_resolver()
            return pid
        self.ensure_user(self.username)
        self._prepare_runtime()
        self._usb_root()
        render, groups = mapped_devices()
        self.process = subprocess.Popen(
            ["unshare", "--mount", "--propagation", "slave", "/bin/bash", LIB / "launch.sh",
             "host", self.username, *namespace_maps(groups)], cwd="/", stdin=subprocess.DEVNULL, start_new_session=True,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C",
                 "CROS_RENDER_NODE": render, "CROS_DEVICE_GROUPS": " ".join(map(str, groups)),
                 "CROS_CAPTURE": "1" if self.capture_allowed and not disable_capture else "0"})
        try:
            parent = self.process.pid
            deadline = time.monotonic() + 30
            while self.process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
                if not TERMINAL.is_socket():
                    continue
                children = subprocess.run(["pgrep", "-P", str(parent)], capture_output=True, text=True)
                for child in children.stdout.split():
                    if not self._anchor(int(child)):
                        continue
                    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as probe:
                        try:
                            probe.connect(str(TERMINAL))
                        except ConnectionRefusedError:
                            continue
                    self.capture_active = Path(f"/proc/{child}/root/run/cros/microphone").is_file()
                    PID.write_text(child + "\n")
                    return int(child)
            raise RuntimeError(f"Debian initialization failed (exit={self.process.poll()})")
        except Exception:
            self.stop(keep_vm=True)
            raise

    def sftp_port(self):
        if not self.is_running():
            return 0
        if self.files is None:
            try:
                self.files = LinuxFiles(self._command)
            except (OSError, AttributeError) as exc:
                print(f"Linux files unavailable: {exc}", flush=True)
                return 0
        return self.files.port

    def watch(self, path, notify):
        if not valid_path(path) or not self.is_running():
            raise ValueError("Not a Linux directory")
        if path in self.watches:
            self.watches.pop(path).close()
        if notify:
            if len(self.watches) >= 64:
                raise ValueError("Too many Linux file watches")
            self.watches[path] = FolderWatch(ROOT / "home" / self.username / path, notify)

    def stop(self, *, keep_vm=False):
        # StopLxdContainer can be followed by StartLxdContainer without a
        # new StartVm. Chrome reattaches the original guest ports then.
        if not keep_vm:
            self.capture_allowed = False
        self.capture_active = False
        for port in list(self.usb):
            if keep_vm:
                self.share_usb(port, False)
            else:
                self.detach_usb(port)
        self.desktop_cache = None
        for watch in self.watches.values():
            watch.close()
        self.watches.clear()
        if self.files:
            self.files.close()
            self.files = None
        pid = self.get_anchor_pid()
        if pid:
            os.kill(pid, signal.SIGTERM)
            for attempt in range(40):
                if not self._anchor(pid):
                    break
                time.sleep(0.05)
            if self._anchor(pid):
                os.kill(pid, signal.SIGKILL)
        if self.process:
            if self.process.poll() is None and not pid:
                self.process.kill()
            self.process.wait(timeout=5)
            self.process = None
        PID.unlink(missing_ok=True)
        TERMINAL.unlink(missing_ok=True)
        self.shares.clear()
        if SHARED.is_dir() and self._is_mountpoint(SHARED):
            run("umount", "-R", SHARED)
        usb = RUNTIME / "usb"
        if usb.is_dir() and self._is_mountpoint(usb):
            run("umount", usb)

    def _command(self, argv, as_root=False):
        pid = self.get_anchor_pid()
        if not pid:
            raise RuntimeError("Container not running")
        cmd = ["nsenter", "-t", str(pid), "-U", "-p", "-m", "-u", "-i", "-r", "-w", "--"]
        if not as_root:
            cmd.extend(["/usr/bin/python3", "-I", "/run/cros/session.py", "exec"])
        return [*cmd, *argv]

    def share_host_path(self, host_path, guest_subpath, writable=True):
        if not valid_path(guest_subpath) or not guest_subpath:
            raise ValueError("Invalid share path")
        if not self.is_running():
            self._prepare_runtime()
        source = Path(host_path)
        target = SHARED / guest_subpath
        for existing in self.shares:
            if target == existing and self.shares[existing] == (source, writable):
                return "/mnt/chromeos/" + guest_subpath
            if target == existing or existing in target.parents or target in existing.parents:
                raise ValueError("Overlapping Linux shares")
        with pinned(source) as descriptor:
            self._mount_share(descriptor, target, writable)
        self.shares[target] = (source, writable)
        return "/mnt/chromeos/" + guest_subpath

    @staticmethod
    def _mount_share(descriptor, target, writable):
        directory = stat.S_ISDIR(os.fstat(descriptor).st_mode)
        if directory:
            target.mkdir(mode=0o755, parents=True, exist_ok=True)
        else:
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            target.touch(mode=0o644)
        options = "remount,bind,nosuid,nodev,noexec," + ("rw" if writable else "ro")
        with tempfile.TemporaryDirectory(dir=RUNTIME) as staging:
            intermediate = Path(staging) / "source"
            if directory:
                intermediate.mkdir()
            else:
                intermediate.touch()
            run("mount", "--no-canonicalize", "--bind", f"/proc/self/fd/{descriptor}", intermediate,
                pass_fds=(descriptor,))
            try:
                run("mount", "-o", options, intermediate)
                run("mount", "--bind", intermediate, target)
            finally:
                run("umount", intermediate)

    def unshare_guest_path(self, guest_path):
        relative = guest_path.removeprefix("/mnt/chromeos/")
        if not valid_path(relative) or SHARED / relative not in self.shares:
            raise ValueError("Not a shared path")
        target = SHARED / relative
        run("umount", target)
        del self.shares[target]
        if target.is_dir():
            target.rmdir()
        else:
            target.unlink()

    def exec_sync(self, argv, as_root=False):
        return subprocess.run(self._command(argv, as_root), capture_output=True, text=True,
                              env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8"})

    def exec_detached(self, argv, username=None, anchor_pid=None):
        return subprocess.Popen(self._command(argv), start_new_session=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def exec_xwayland(self, argv, username=None, width=1600, height=1068):
        return self.exec_detached(["env", f"XWL_GEOM={width}x{height}", "xwayland-run", *argv])

    def app_signature(self):
        result = []
        for relative in ("usr/share/applications", "usr/local/share/applications",
                         f"home/{self.username}/.local/share/applications"):
            try:
                with pinned(ROOT / relative) as descriptor:
                    with os.scandir(f"/proc/self/fd/{descriptor}") as entries:
                        result.extend((relative, item.name, item.stat(follow_symlinks=False).st_mtime_ns)
                                      for item in entries if item.name.endswith(".desktop"))
            except (OSError, ValueError):
                continue
        return tuple(sorted(result))

    def scan_desktop_apps(self):
        signature = self.app_signature()
        if self.desktop_cache is None or self.desktop_cache[0] != signature:
            command = self._command(["python3", "-I", "/run/cros/desktop.py"])
            output = subprocess.check_output(command, timeout=DESKTOP_TIMEOUT)
            self.desktop_cache = signature, json.loads(output)
        return self.desktop_cache[1]

    def find_icon_png(self, icon_name):
        if not icon_name:
            return b""
        command = self._command(["python3", "-I", "/run/cros/desktop.py", icon_name])
        return subprocess.check_output(command, timeout=DESKTOP_TIMEOUT)
