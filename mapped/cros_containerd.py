#!/usr/bin/env python3
import json
import os
import re
import shlex
import socket
import struct
import subprocess
import sys
import tempfile
import threading

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pb
from container_mgr import ROOT_SRC
from mapped import MappedContainerManager

STATE_FILE = "/mnt/stateful_partition/debian13/state.json"
TERMINA_DLC_ROOT = "/run/imageloader/termina-dlc/package/root"
DESKTOP_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def log(msg):
    line = f"[{os.getpid()}] {msg}\n"
    sys.stdout.write(line)
    sys.stdout.flush()


def load_state(mgr):
    has_rootfs = mgr.is_installed()
    default = {
        "dlc_installed": False,
        "disk_created": has_rootfs,
        "container_created": has_rootfs,
        "owner_id": "",
        "username": "chronos",
        "disk_size": 10 * 1024 * 1024 * 1024,
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as source:
                default.update(json.load(source))
        except (ValueError, OSError) as exc:
            log(f"Cannot read Linux state: {exc}")
    default["container_created"] = has_rootfs
    return default


def save_state(st):
    parent = os.path.dirname(STATE_FILE)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=parent, delete=False) as output:
        json.dump(st, output, indent=2)
    os.replace(output.name, STATE_FILE)


def check_owner(state, owner):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", owner):
        raise ValueError("Invalid owner")
    if state.get("owner_id") not in ("", owner):
        raise ValueError("Debian belongs to a different user")


def check_primary(bus, state, owner):
    check_owner(state, owner)
    manager = bus.get_object("org.chromium.SessionManager", "/org/chromium/SessionManager", introspect=False)
    session = dbus.Interface(manager, "org.chromium.SessionManagerInterface")
    if session.RetrievePrimarySession(timeout=3)[1] != owner:
        raise ValueError("Linux requires the active primary user")


def check_device_caller(bus, sender):
    if bus.get_unix_user(sender) == 0:
        return
    daemon = dbus.Interface(bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus",
                                          introspect=False), "org.freedesktop.DBus")
    if daemon.GetConnectionUnixProcessID(sender) != daemon.GetConnectionUnixProcessID(
            "org.chromium.VmApplicationsService"):
        raise ValueError("Device sharing requires Chrome")


def failure(status, exc, reason=2):
    return dbus.ByteArray(pb.f_varint(1, status) + pb.f_bytes(reason, str(exc)[:300]))


def encode_dlc_state(dlc_id, installed=True):
    if installed:
        return (
            pb.f_varint(1, 2)
            + pb.f_bytes(2, dlc_id)
            + pb.f_bytes(3, TERMINA_DLC_ROOT)
            + pb.f_double(4, 1.0)
            + pb.f_bytes(5, "org.chromium.DlcServiceInterface.NONE")
            + pb.f_bool(6, True)
            + pb.f_bytes(7, ROOT_SRC)
        )
    return (
        pb.f_varint(1, 0)
        + pb.f_bytes(2, dlc_id)
        + pb.f_double(4, 0.0)
        + pb.f_bytes(5, "org.chromium.DlcServiceInterface.NONE")
    )


def encode_os_release():
    return (
        pb.f_bytes(1, "Debian GNU/Linux 13 (trixie)")
        + pb.f_bytes(2, "Debian GNU/Linux")
        + pb.f_bytes(3, "13 (trixie)")
        + pb.f_bytes(4, "13")
        + pb.f_bytes(5, "debian")
    )


def encode_vm_info(pid, cid, handle=1):
    ip_int = struct.unpack("<I", socket.inet_aton("127.0.0.1"))[0]
    return (
        pb.f_fixed32(1, ip_int)
        + pb.f_varint(2, pid)
        + pb.f_varint(3, cid)
        + pb.f_varint(4, handle)
        + pb.f_bytes(5, "cros-container-token")
        + pb.f_varint(6, 1)
        + pb.f_varint(8, 1)
    )


def dir_disk_usage():
    os.makedirs(os.path.dirname(ROOT_SRC), mode=0o700, exist_ok=True)
    target = ROOT_SRC if os.path.exists(ROOT_SRC) else os.path.dirname(ROOT_SRC)
    st = os.statvfs(target)
    avail = st.f_bavail * st.f_frsize
    used = int(subprocess.check_output(["du", "-skx", target]).split()[0]) * 1024
    return used, avail


class DlcServiceProxy(dbus.service.Object):
    def __init__(self, bus, state):
        super().__init__(bus, "/org/chromium/DlcService")
        self.bus = bus
        self.state = state

        bus.add_signal_receiver(self._relay, signal_name="DlcStateChanged",
                                dbus_interface="org.chromium.DlcServiceInterface",
                                bus_name="org.chromium.DlcRealSvc", path="/org/chromium/DlcService")

    def _relay(self, raw):
        if pb.get_str(pb.decode_fields(bytes(raw)), 2) != "termina-dlc":
            self.DlcStateChanged(dbus.ByteArray(raw))

    def _real_iface(self):
        obj = self.bus.get_object("org.chromium.DlcRealSvc", "/org/chromium/DlcService")
        return dbus.Interface(obj, "org.chromium.DlcServiceInterface")

    @dbus.service.signal("org.chromium.DlcServiceInterface", signature="ay")
    def DlcStateChanged(self, dlc_state_bytes):
        pass

    @dbus.service.method("org.chromium.DlcServiceInterface", in_signature="ay", out_signature="")
    def Install(self, req_bytes):
        f = pb.decode_fields(bytes(req_bytes))
        dlc_id = pb.get_str(f, 1)
        log(f"DlcService.Install id={dlc_id}")
        if dlc_id == "termina-dlc":
            os.makedirs(TERMINA_DLC_ROOT, exist_ok=True)
            self.state["dlc_installed"] = True
            save_state(self.state)
            st_bytes = encode_dlc_state("termina-dlc", True)
            GLib.idle_add(lambda: (self.DlcStateChanged(dbus.ByteArray(st_bytes)), False)[1])
            return
        self._real_iface().Install(req_bytes)

    @dbus.service.method("org.chromium.DlcServiceInterface", in_signature="s", out_signature="")
    def Uninstall(self, dlc_id):
        log(f"DlcService.Uninstall id={dlc_id}")
        if dlc_id == "termina-dlc":
            self.state["dlc_installed"] = False
            save_state(self.state)
            st_bytes = encode_dlc_state("termina-dlc", False)
            GLib.idle_add(lambda: (self.DlcStateChanged(dbus.ByteArray(st_bytes)), False)[1])
            return
        self._real_iface().Uninstall(dlc_id)

    @dbus.service.method("org.chromium.DlcServiceInterface", in_signature="s", out_signature="")
    def Purge(self, dlc_id):
        log(f"DlcService.Purge id={dlc_id}")
        if dlc_id == "termina-dlc":
            self.state["dlc_installed"] = False
            save_state(self.state)
            st_bytes = encode_dlc_state("termina-dlc", False)
            GLib.idle_add(lambda: (self.DlcStateChanged(dbus.ByteArray(st_bytes)), False)[1])
            return
        self._real_iface().Purge(dlc_id)

    @dbus.service.method("org.chromium.DlcServiceInterface", in_signature="s", out_signature="ay")
    def GetDlcState(self, dlc_id):
        log(f"DlcService.GetDlcState id={dlc_id}")
        if dlc_id == "termina-dlc":
            os.makedirs(TERMINA_DLC_ROOT, exist_ok=True)
            return dbus.ByteArray(encode_dlc_state("termina-dlc", self.state.get("dlc_installed", False)))
        return self._real_iface().GetDlcState(dlc_id)

    @dbus.service.method("org.chromium.DlcServiceInterface", in_signature="", out_signature="ay")
    def GetExistingDlcs(self):
        log("DlcService.GetExistingDlcs")
        raw = bytes(self._real_iface().GetExistingDlcs())
        if self.state.get("dlc_installed"):
            info = (
                pb.f_bytes(1, "termina-dlc")
                + pb.f_bytes(2, "Termina Container (Debian 13)")
                + pb.f_bytes(3, "Native ARM64 Debian 13 trixie Linux container")
                + pb.f_varint(4, dir_disk_usage()[0])
                + pb.f_bool(5, True)
            )
            raw = raw + pb.f_bytes(1, info)
        return dbus.ByteArray(raw)

    @dbus.service.method("org.chromium.DlcServiceInterface", in_signature="ay", out_signature="ay")
    def GetInstalled2(self, req_bytes):
        log("DlcService.GetInstalled2")
        raw = bytes(self._real_iface().GetInstalled2(req_bytes))
        if self.state.get("dlc_installed"):
            raw = raw + pb.f_bytes(1, encode_dlc_state("termina-dlc", True))
        return dbus.ByteArray(raw)


class VmConciergeService(dbus.service.Object):
    def __init__(self, bus, mgr, state, cicerone):
        super().__init__(bus, "/org/chromium/VmConcierge")
        self.bus = bus
        self.mgr = mgr
        self.state = state
        self.cicerone = cicerone
        self.active = mgr.is_running()
        if hasattr(mgr, "reap_usb"):
            GLib.timeout_add(250, mgr.reap_usb)

    def _info(self):
        return encode_vm_info(self.mgr.get_anchor_pid() or os.getpid(), self.mgr.cid)

    @dbus.service.signal("org.chromium.VmConcierge", signature="ay")
    def VmStartedSignal(self, data):
        pass

    @dbus.service.signal("org.chromium.VmConcierge", signature="ay")
    def VmStoppedSignal(self, data):
        pass

    @dbus.service.signal("org.chromium.VmConcierge", signature="ay")
    def VmStoppingSignal(self, data):
        pass

    @dbus.service.signal("org.chromium.VmConcierge", signature="ay")
    def DiskImageProgress(self, data):
        pass

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def GetVmLaunchAllowed(self, req):
        log("VmConcierge.GetVmLaunchAllowed")
        return dbus.ByteArray(pb.f_bool_always(1, True))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def ListVms(self, req):
        f = pb.decode_fields(bytes(req))
        owner = pb.get_str(f, 1)
        log("VmConcierge.ListVms")
        out = pb.f_bool_always(1, True)
        if self.active and owner == self.state["owner_id"]:
            ext = (
                pb.f_bytes(1, "termina")
                + pb.f_bytes(2, owner or self.state.get("owner_id", ""))
                + pb.f_bytes(3, self._info())
                + pb.f_varint(4, 1)
            )
            out += pb.f_bytes(3, ext)
        return dbus.ByteArray(out)

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def GetVmInfo(self, req):
        f = pb.decode_fields(bytes(req))
        name = pb.get_str(f, 1)
        if name == "termina" and self.active and pb.get_str(f, 2) == self.state["owner_id"]:
            pid = self.mgr.get_anchor_pid() or os.getpid()
            log(f"VmConcierge.GetVmInfo name={name} -> RUNNING pid={pid}")
            return dbus.ByteArray(pb.f_bool_always(1, True) + pb.f_bytes(2, self._info()))
        return dbus.ByteArray(pb.f_bool_always(1, False))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ayah", out_signature="ay")
    def CreateDiskImage(self, req, fds):
        for fd in fds:
            try:
                os.close(fd.take())
            except Exception:
                pass
        f = pb.decode_fields(bytes(req))
        owner = pb.get_str(f, 1)
        name = pb.get_str(f, 2) or "termina"
        sz = pb.get_int(f, 3) or self.state["disk_size"]
        log(f"VmConcierge.CreateDiskImage name={name} size={sz}")
        if name != "termina":
            return failure(3, "Only the default Linux VM is supported", reason=3)
        try:
            check_primary(self.bus, self.state, owner)
        except (ValueError, dbus.DBusException) as exc:
            return failure(3, exc, reason=3)
        status = 2 if self.state["disk_created"] else 1
        self.state["disk_created"] = True
        self.state["owner_id"] = owner
        self.state["disk_size"] = sz
        save_state(self.state)
        return dbus.ByteArray(pb.f_varint(1, status) + pb.f_bytes(2, ROOT_SRC))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def DestroyDiskImage(self, req):
        f = pb.decode_fields(bytes(req))
        name = pb.get_str(f, 2)
        log(f"VmConcierge.DestroyDiskImage name={name}")
        if name != "termina" or not self.state["owner_id"] or pb.get_str(f, 1) != self.state["owner_id"]:
            return dbus.ByteArray(pb.f_varint(1, 4))
        try:
            check_primary(self.bus, self.state, self.state["owner_id"])
        except (ValueError, dbus.DBusException) as exc:
            return failure(3, exc, reason=3)
        if self.cicerone._bootstrap_lock.locked():
            return failure(3, "Debian installation is still active", reason=3)
        self.active = False
        self.mgr.stop()
        self.mgr.retire()
        self.state["disk_created"] = False
        self.state["owner_id"] = ""
        self.state["username"] = "chronos"
        self.state["container_created"] = False
        save_state(self.state)
        return dbus.ByteArray(pb.f_varint(1, 5))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def ListVmDisks(self, req):
        f = pb.decode_fields(bytes(req))
        owner = pb.get_str(f, 1)
        log("VmConcierge.ListVmDisks")
        used, avail = dir_disk_usage()
        out = pb.f_bool_always(1, True)
        if self.state["disk_created"] and owner == self.state["owner_id"] and pb.get_str(f, 4) in ("", "termina"):
            dinfo = (
                pb.f_bytes(1, "termina")
                + pb.f_varint(2, 0)
                + pb.f_varint(3, used)
                + pb.f_varint(4, used)
                + pb.f_varint(5, 0)
                + pb.f_varint(6, 0)
                + pb.f_bytes(7, ROOT_SRC)
                + pb.f_varint(8, avail)
                + pb.f_varint(9, 1)
                + pb.f_bool(10, True)
            )
            out += pb.f_bytes(2, dinfo) + pb.f_varint(4, used)
        return dbus.ByteArray(out)

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def DiskImageStatus(self, req):
        return dbus.ByteArray(pb.f_varint(2, 1))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def ResizeDiskImage(self, req):
        return failure(3, "Native Debian storage grows with the STATE filesystem")

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ayah", out_signature="ay", sender_keyword="sender")
    def StartVm(self, req, fds, sender=None):
        for fd in fds:
            try:
                os.close(fd.take())
            except Exception:
                pass
        f = pb.decode_fields(bytes(req))
        name = pb.get_str(f, 4) or "termina"
        owner = pb.get_str(f, 7)
        if name != "termina":
            return dbus.ByteArray(pb.f_varint(4, 3) + pb.f_bytes(2, "Unsupported VM"))
        try:
            check_primary(self.bus, self.state, owner)
            capture = pb.get_int(f, 11) == 1
            if capture:
                check_device_caller(self.bus, sender)
        except (ValueError, dbus.DBusException) as exc:
            return dbus.ByteArray(pb.f_varint(4, 3) + pb.f_bytes(2, str(exc)))
        log(f"VmConcierge.StartVm name={name}")
        os.makedirs(TERMINA_DLC_ROOT, exist_ok=True)
        self.state["owner_id"] = owner
        save_state(self.state)
        already_running = self.active
        if not already_running:
            self.mgr.capture_allowed = capture
        self.active = True
        vminfo = self._info()

        def _emit():
            if not self.active or owner != self.state["owner_id"]:
                return False
            sig = pb.f_bytes(1, name) + pb.f_bytes(2, owner) + pb.f_bytes(3, vminfo) + pb.f_varint(4, 1)
            self.VmStartedSignal(dbus.ByteArray(sig))
            self.cicerone.emit_tremplin_started(name, owner)
            return False

        if not already_running:
            GLib.timeout_add(150, _emit)
        return dbus.ByteArray(pb.f_bool_always(1, True) + pb.f_bytes(3, vminfo)
                              + pb.f_varint(4, 1 if already_running else 2) + pb.f_varint(5, 1))

    def _usb_request(self, req, sender):
        fields = pb.decode_fields(bytes(req))
        owner = pb.get_str(fields, 2)
        if (not self.active or pb.get_str(fields, 1) != "termina" or owner != self.state["owner_id"]
                or not hasattr(self.mgr, "usb")):
            raise ValueError("VM not found")
        check_device_caller(self.bus, sender)
        check_primary(self.bus, self.state, owner)
        self.mgr.reap_usb()
        return fields

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ayh", out_signature="ay", sender_keyword="sender")
    def AttachUsbDevice(self, req, device, sender=None):
        fd = device.take()
        try:
            fields = self._usb_request(req, sender)
            port = self.mgr.attach_usb(fd, pb.get_int(fields, 3), pb.get_int(fields, 5), pb.get_int(fields, 6))
            return dbus.ByteArray(pb.f_bool(1, True) + pb.f_varint(2, port))
        except (ValueError, OSError, subprocess.SubprocessError, dbus.DBusException) as exc:
            return failure(0, exc, reason=3)
        finally:
            os.close(fd)

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay", sender_keyword="sender")
    def DetachUsbDevice(self, req, sender=None):
        try:
            fields = self._usb_request(req, sender)
            self.mgr.detach_usb(pb.get_int(fields, 3))
            return dbus.ByteArray(pb.f_bool(1, True))
        except (ValueError, OSError, dbus.DBusException) as exc:
            return failure(0, exc)

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay", sender_keyword="sender")
    def ListUsbDevices(self, req, sender=None):
        try:
            self._usb_request(req, sender)
        except (ValueError, OSError, dbus.DBusException):
            return dbus.ByteArray(pb.f_bool_always(1, False))
        result = pb.f_bool(1, True)
        for port, share in self.mgr.usb.items():
            result += pb.f_bytes(2, pb.f_varint(1, port) + pb.f_varint(2, share.vendor) + pb.f_varint(3, share.product))
        return dbus.ByteArray(result)

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def StopVm(self, req):
        f = pb.decode_fields(bytes(req))
        name = pb.get_str(f, 1) or "termina"
        owner = pb.get_str(f, 2)
        if name != "termina" or not owner or owner != self.state["owner_id"]:
            return failure(0, "VM not found")
        self.active = False
        log(f"VmConcierge.StopVm name={name}")
        self.mgr.stop()
        sig_c = pb.f_bytes(1, name) + pb.f_bytes(2, "penguin") + pb.f_bytes(3, owner)
        self.cicerone.ContainerShutdown(dbus.ByteArray(sig_c))
        sig_v = pb.f_bytes(1, name) + pb.f_bytes(2, owner) + pb.f_varint(3, self.mgr.cid) + pb.f_varint(4, 1)
        self.VmStoppedSignal(dbus.ByteArray(sig_v))
        return dbus.ByteArray(pb.f_bool_always(1, True))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def SetUpVmUser(self, req):
        f = pb.decode_fields(bytes(req))
        if not self.state["owner_id"] or pb.get_str(f, 2) != self.state["owner_id"] or pb.get_str(f, 1) != "termina":
            return failure(0, "Unsupported Linux VM or owner")
        username = pb.get_str(f, 3) or self.state.get("username", "chronos")
        log(f"VmConcierge.SetUpVmUser username={username}")
        if self.mgr.is_installed():
            username = self.mgr.ensure_user(username)
        self.state["username"] = username
        save_state(self.state)
        return dbus.ByteArray(pb.f_bool_always(1, True) + pb.f_bytes(3, username))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def ModifyFakePowerConfig(self, req):
        return dbus.ByteArray(pb.f_bool_always(1, True))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def SetVmCpuRestriction(self, req):
        return dbus.ByteArray(pb.f_bool_always(1, True))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def ReclaimVmMemory(self, req):
        return dbus.ByteArray(pb.f_bool_always(1, True))

    @dbus.service.method("org.chromium.VmConcierge", in_signature="ay", out_signature="ay")
    def GetVmEnterpriseReportingInfo(self, req):
        return dbus.ByteArray(pb.f_bool_always(1, True) + pb.f_bytes(3, os.uname().release))


class VmCiceroneService(dbus.service.Object):
    def __init__(self, bus, mgr, state):
        super().__init__(bus, "/org/chromium/VmCicerone")
        self.bus = bus
        self.mgr = mgr
        self.state = state
        self._bootstrap_lock = threading.Lock()
        self._package_lock = threading.Lock()
        self.terminals = {}
        self._last_apps_sig = (
            self._compute_apps_sig() if (state.get("container_created") and mgr.is_running()) else None
        )
        GLib.timeout_add_seconds(3, self._watch_apps)
        if state.get("container_created") and mgr.is_running():
            GLib.timeout_add_seconds(
                1, lambda: (self.push_app_list("termina", "penguin", self.state.get("owner_id", "")), False)[1]
            )

    def _matches(self, fields, owner_field=3):
        return (bool(self.state["owner_id"]) and pb.get_str(fields, owner_field) == self.state["owner_id"]
                and pb.get_str(fields, 1) == "termina" and pb.get_str(fields, 2) in ("", "penguin"))

    def _share_usb(self, req, sender, enabled):
        fields = pb.decode_fields(bytes(req))
        owner = pb.get_str(fields, 3 if enabled else 2)
        if (pb.get_str(fields, 1) != "termina" or owner != self.state["owner_id"]
                or (enabled and pb.get_str(fields, 2) != "penguin") or not hasattr(self.mgr, "usb")):
            return failure(2, "Unknown Linux guest")
        try:
            check_device_caller(self.bus, sender)
            check_primary(self.bus, self.state, owner)
            self.mgr.reap_usb()
            self.mgr.share_usb(pb.get_int(fields, 4 if enabled else 3), enabled)
            return dbus.ByteArray(pb.f_varint(1, 1))
        except (ValueError, OSError, dbus.DBusException) as exc:
            return failure(3 if enabled else 2, exc)

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay", sender_keyword="sender")
    def AttachUsbToContainer(self, req, sender=None):
        return self._share_usb(req, sender, True)

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay", sender_keyword="sender")
    def DetachUsbFromContainer(self, req, sender=None):
        return self._share_usb(req, sender, False)

    def _compute_apps_sig(self):
        if hasattr(self.mgr, "app_signature"):
            return self.mgr.app_signature()
        sig = []
        for d in self.mgr.desktop_app_dirs():
            try:
                for fn in sorted(os.listdir(d)):
                    if fn.endswith(".desktop"):
                        p = os.path.join(d, fn)
                        try:
                            sig.append((p, os.stat(p).st_mtime_ns))
                        except OSError:
                            pass
            except OSError:
                pass
        return tuple(sig)

    def _watch_apps(self):
        try:
            for pid, (sender, child) in list(self.terminals.items()):
                if not self.bus.name_has_owner(sender):
                    self.terminals.pop(pid)
            if self.state.get("container_created") and self.mgr.is_running():
                self.mgr.refresh_resolver()
                sig = self._compute_apps_sig()
                if sig != self._last_apps_sig:
                    owner = self.state.get("owner_id", "")
                    log("Detected .desktop app change inside container, refreshing ChromeOS app list")
                    self.push_app_list("termina", "penguin", owner)
        except Exception as e:
            log(f"app watch error: {e}")
        return True

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def TremplinStarted(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def StartLxdProgress(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def LxdContainerCreated(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def LxdContainerDownloading(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def LxdContainerDeleted(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def LxdContainerStarting(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def ContainerStarted(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def ContainerShutdown(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def InstallLinuxPackageProgress(self, data):
        pass

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def PendingAppListUpdates(self, data):
        pass

    def emit_tremplin_started(self, vm_name, owner_id):
        log(f"Emit TremplinStarted vm={vm_name}")
        self.TremplinStarted(dbus.ByteArray(pb.f_bytes(1, vm_name) + pb.f_bytes(2, owner_id)))

    def push_app_list(self, vm_name, container_name, owner_id):
        signature = self._compute_apps_sig()
        try:
            apps = self.mgr.scan_desktop_apps()
        except DESKTOP_ERRORS as exc:
            self._last_apps_sig = None
            log(f"Will retry desktop scan: {exc}")
            return
        app_msgs = b""
        for a in apps:
            entry = pb.f_bytes(1, "") + pb.f_bytes(2, a["name"])
            loc_str = pb.f_bytes(1, entry)
            app_pb = pb.f_bytes(1, a["desktop_file_id"]) + pb.f_bytes(2, loc_str)
            for m in a["mime_types"]:
                app_pb += pb.f_bytes(4, m)
            app_pb += pb.f_bool_always(5, a["no_display"])
            if a["wm_class"]:
                app_pb += pb.f_bytes(6, a["wm_class"])
            if a["exec"]:
                app_pb += pb.f_bytes(12, a["exec"])
            app_pb += pb.f_bool_always(13, False)
            app_msgs += pb.f_bytes(1, app_pb)
        alist = (
            app_msgs
            + pb.f_bytes(2, vm_name)
            + pb.f_bytes(3, container_name)
            + pb.f_bytes(4, owner_id)
            + pb.f_varint(5, 0)
        )
        try:
            obj = self.bus.get_object("org.chromium.VmApplicationsService", "/org/chromium/VmApplicationsService")
            iface = dbus.Interface(obj, "org.chromium.VmApplicationsService")
            iface.UpdateApplicationList(dbus.ByteArray(alist))
            self._last_apps_sig = signature
            log(f"Pushed {len(apps)} apps to VmApplicationsService")
        except Exception as e:
            self._last_apps_sig = None
            log(f"UpdateApplicationList error: {e}")

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def StartLxd(self, req):
        f = pb.decode_fields(bytes(req))
        vm_name = pb.get_str(f, 1) or "termina"
        owner = pb.get_str(f, 2)
        log(f"VmCicerone.StartLxd vm={vm_name}")
        if vm_name != "termina" or not owner or owner != self.state["owner_id"]:
            return failure(3, "Unsupported Linux VM or owner")
        return dbus.ByteArray(pb.f_varint(1, 2))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def CreateLxdContainer(self, req):
        f = pb.decode_fields(bytes(req))
        vm_name = pb.get_str(f, 1) or "termina"
        cname = pb.get_str(f, 2) or "penguin"
        owner = pb.get_str(f, 3) or self.state.get("owner_id", "")
        log(f"VmCicerone.CreateLxdContainer vm={vm_name} cname={cname}")
        if not self._matches(f):
            return failure(3, "Unsupported Linux container or owner")
        try:
            check_primary(self.bus, self.state, owner)
        except (ValueError, dbus.DBusException) as exc:
            return failure(3, exc)
        if self.mgr.is_installed():
            self.state["container_created"] = True
            save_state(self.state)
            return dbus.ByteArray(pb.f_varint(1, 2))
        if not self._bootstrap_lock.acquire(blocking=False):
            return dbus.ByteArray(pb.f_varint(1, 1))
        identity = pb.f_bytes(1, vm_name) + pb.f_bytes(2, cname) + pb.f_bytes(3, owner)

        def progress(percent, message):
            log(f"Bootstrap progress {percent}%: {message}")
            data = identity + pb.f_varint(4, max(0, min(100, int(percent))))
            GLib.idle_add(self.LxdContainerDownloading, dbus.ByteArray(data))

        def complete(error):
            try:
                self.state["container_created"] = not error and self.mgr.is_installed()
                save_state(self.state)
                status = 1 if self.state["container_created"] else 4
                data = identity + pb.f_varint(4, status) + pb.f_bytes(5, error)
                self.LxdContainerCreated(dbus.ByteArray(data))
            finally:
                self._bootstrap_lock.release()
            return False

        def bootstrap():
            try:
                self.mgr.bootstrap_rootfs(progress_cb=progress)
                GLib.idle_add(complete, "")
            except Exception as exc:
                log(f"CreateLxdContainer bootstrap FAILED: {exc}")
                GLib.idle_add(complete, str(exc)[:300] or "Debian installation failed")

        threading.Thread(target=bootstrap, daemon=True).start()
        return dbus.ByteArray(pb.f_varint(1, 1))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def DeleteLxdContainer(self, req):
        f = pb.decode_fields(bytes(req))
        vm_name = pb.get_str(f, 1) or "termina"
        cname = pb.get_str(f, 2) or "penguin"
        owner = pb.get_str(f, 3) or self.state.get("owner_id", "")
        log(f"VmCicerone.DeleteLxdContainer vm={vm_name} cname={cname}")
        if not self._matches(f):
            return failure(3, "Unsupported Linux container or owner")
        try:
            check_primary(self.bus, self.state, owner)
        except (ValueError, dbus.DBusException) as exc:
            return failure(3, exc)
        if self._bootstrap_lock.locked():
            return failure(3, "Debian installation is still active")
        self.mgr.stop()
        self.mgr.retire()
        self.state["container_created"] = False
        save_state(self.state)

        def _emit():
            sig = pb.f_bytes(1, vm_name) + pb.f_bytes(2, cname) + pb.f_bytes(3, owner) + pb.f_varint(4, 1)
            self.LxdContainerDeleted(dbus.ByteArray(sig))
            return False

        GLib.timeout_add(100, _emit)
        return dbus.ByteArray(pb.f_varint(1, 1))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def StartLxdContainer(self, req):
        f = pb.decode_fields(bytes(req))
        vm_name = pb.get_str(f, 1) or "termina"
        cname = pb.get_str(f, 2) or "penguin"
        owner = pb.get_str(f, 3) or self.state.get("owner_id", "")
        log(f"VmCicerone.StartLxdContainer vm={vm_name} cname={cname}")
        if not self._matches(f):
            return failure(3, "Unsupported Linux container or owner")
        if not self.mgr.is_installed():
            return failure(3, "Debian is not installed")
        try:
            check_primary(self.bus, self.state, owner)
            if hasattr(self.mgr, "reap_usb"):
                self.mgr.start(disable_capture=bool(pb.get_int(f, 7)))
            else:
                self.mgr.start()
        except Exception as exc:
            log(f"Debian start failed: {exc}")
            return failure(3, exc)
        self.state["container_created"] = True
        self.state["username"] = self.mgr.username
        save_state(self.state)
        username = self.mgr.username
        os_rel = encode_os_release()

        def _emit():
            if not self.mgr.is_running() or owner != self.state["owner_id"]:
                return False
            sig = (
                pb.f_bytes(1, vm_name)
                + pb.f_bytes(2, cname)
                + pb.f_bytes(3, owner)
                + pb.f_bytes(4, username)
                + pb.f_bytes(5, f"/home/{username}")
                + pb.f_bytes(6, "127.0.0.1")
                + pb.f_varint(7, self.mgr.sftp_port())
                + pb.f_bytes(8, "cros-container-token")
            )
            starting = (pb.f_bytes(1, vm_name) + pb.f_bytes(2, cname) + pb.f_bytes(3, owner)
                        + pb.f_varint(4, 1) + pb.f_bytes(6, os_rel))
            self.LxdContainerStarting(dbus.ByteArray(starting))
            self.ContainerStarted(dbus.ByteArray(sig))
            self.push_app_list(vm_name, cname, owner)
            return False

        GLib.timeout_add(150, _emit)
        return dbus.ByteArray(pb.f_varint(1, 4) + pb.f_bytes(3, os_rel))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def StopLxdContainer(self, req):
        f = pb.decode_fields(bytes(req))
        vm_name = pb.get_str(f, 1) or "termina"
        cname = pb.get_str(f, 2) or "penguin"
        owner = pb.get_str(f, 3) or self.state.get("owner_id", "")
        log(f"VmCicerone.StopLxdContainer vm={vm_name} cname={cname}")
        if not self._matches(f):
            return failure(3, "Container not found")
        if hasattr(self.mgr, "reap_usb"):
            self.mgr.stop(keep_vm=True)
        else:
            self.mgr.stop()
        sig = pb.f_bytes(1, vm_name) + pb.f_bytes(2, cname) + pb.f_bytes(3, owner)
        self.ContainerShutdown(dbus.ByteArray(sig))
        return dbus.ByteArray(pb.f_varint(1, 1))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def GetLxdContainerUsername(self, req):
        log("VmCicerone.GetLxdContainerUsername")
        if not self._matches(pb.decode_fields(bytes(req))) or not self.mgr.is_installed():
            return failure(2, "Container not found", reason=3)
        username = self.mgr.username
        return dbus.ByteArray(pb.f_varint(1, 1) + pb.f_bytes(2, username) + pb.f_bytes(4, f"/home/{username}"))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def GetGarconSessionInfo(self, req):
        if not self._matches(pb.decode_fields(bytes(req))) or not self.mgr.is_running():
            return failure(2, "Container not running")
        username = self.mgr.username
        return dbus.ByteArray(pb.f_varint(1, 3) + pb.f_bytes(3, username)
                              + pb.f_bytes(4, f"/home/{username}") + pb.f_varint(5, self.mgr.sftp_port()))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def SetUpLxdContainerUser(self, req):
        f = pb.decode_fields(bytes(req))
        username = pb.get_str(f, 4) or self.state["username"]
        if not self._matches(f):
            return failure(3, "Container not found")
        try:
            check_owner(self.state, pb.get_str(f, 3))
            actual = self.mgr.ensure_user(username)
        except Exception as exc:
            return failure(3, exc)
        self.state["username"] = actual
        save_state(self.state)
        return dbus.ByteArray(pb.f_varint(1, 1 if username == actual else 2) + pb.f_bytes(3, actual))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def LaunchContainerApplication(self, req):
        f = pb.decode_fields(bytes(req))
        desktop_id = pb.get_str(f, 3)
        files = pb.get_strs(f, 5)
        if not self._matches(f, 4) or not self.mgr.is_running():
            return failure(0, "Container not running")
        log(f"VmCicerone.LaunchContainerApplication desktop_id={desktop_id}")
        try:
            app = next((item for item in self.mgr.scan_desktop_apps() if item["desktop_file_id"] == desktop_id), None)
            if not app:
                return failure(0, f"Unknown app {desktop_id}")
            parts = [arg for arg in shlex.split(app["exec"]) if arg not in ("%u", "%U", "%f", "%F", "%i", "%c", "%k")]
            if not parts:
                return failure(0, "Missing application command")
        except DESKTOP_ERRORS as exc:
            return failure(0, exc)
        parts.extend(files)
        cats = app.get("categories", "").lower()
        exec_l = app.get("exec", "").lower()
        did_l = desktop_id.lower()
        use_xwayland = "winrun" not in exec_l and (
            "game" in cats.split(";")
            or any(k in exec_l for k in ("wine", "proton", "lutris", "gamescope", "steam"))
            or any(k in did_l for k in ("steam", "lutris", "heroic"))
        )
        try:
            if use_xwayland:
                self.mgr.exec_xwayland(parts)
            else:
                self.mgr.exec_detached(parts)
        except DESKTOP_ERRORS as exc:
            return failure(0, exc)
        return dbus.ByteArray(pb.f_bool_always(1, True))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def GetContainerAppIcon(self, req):
        f = pb.decode_fields(bytes(req))
        if not self._matches(f, 6) or not self.mgr.is_running():
            return dbus.ByteArray(b"")
        ids = pb.get_strs(f, 3)
        log(f"VmCicerone.GetContainerAppIcon ids={ids}")
        try:
            apps = {item["desktop_file_id"]: item for item in self.mgr.scan_desktop_apps()}
        except DESKTOP_ERRORS as exc:
            log(f"Desktop scan unavailable: {exc}")
            return dbus.ByteArray(b"")
        out = b""
        for did in ids:
            app = apps.get(did)
            if not app:
                continue
            try:
                icon_bytes = self.mgr.find_icon_png(app["icon"])
            except DESKTOP_ERRORS as exc:
                log(f"Icon unavailable for {did}: {exc}")
                continue
            if icon_bytes:
                fmt = 1 if icon_bytes.lstrip().startswith(b"<") else 0
                di = pb.f_bytes(1, did) + pb.f_bytes(2, icon_bytes) + pb.f_varint(3, fmt)
                out += pb.f_bytes(1, di)
        return dbus.ByteArray(out)

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay", sender_keyword="sender")
    def RegisterVshSession(self, req, sender=None):
        fields = pb.decode_fields(bytes(req))
        host = pb.get_int(fields, 4)
        child = pb.get_int(fields, 5)
        if not self._matches(fields) or not self.mgr.is_running() or not 0 <= child <= 4194304:
            return failure(0, "Invalid terminal")
        dbus_obj = self.bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus", introspect=False)
        daemon = dbus.Interface(dbus_obj, "org.freedesktop.DBus")
        if host != daemon.GetConnectionUnixProcessID(sender) or self.bus.get_unix_user(sender) != 1000:
            return failure(0, "Not the terminal owner")
        if child:
            self.terminals[host] = (sender, child)
        else:
            self.terminals.pop(host, None)
        return dbus.ByteArray(pb.f_bool(1, True))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def GetVshSession(self, req):
        fields = pb.decode_fields(bytes(req))
        session = self.terminals.get(pb.get_int(fields, 4))
        if not self._matches(fields) or not session or not self.mgr.is_running() or not self.bus.name_has_owner(session[0]):
            return failure(0, "No active terminal")
        return dbus.ByteArray(pb.f_bool(1, True) + pb.f_varint(3, session[1]))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def ConfigureForArcSideload(self, req):
        return dbus.ByteArray(pb.f_varint(1, 2))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def ListRunningContainers(self, req):
        log("VmCicerone.ListRunningContainers")
        out = b""
        owner = pb.get_str(pb.decode_fields(bytes(req)), 1)
        if self.mgr.is_running() and owner == self.state["owner_id"]:
            entry = (pb.f_bytes(1, "termina") + pb.f_bytes(2, "penguin")
                     + pb.f_bytes(3, encode_os_release()) + pb.f_bytes(4, "cros-container-token"))
            out += pb.f_bytes(1, entry)
        return dbus.ByteArray(out)

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def GetLinuxPackageInfo(self, req):
        f = pb.decode_fields(bytes(req))
        fpath = pb.get_str(f, 4)
        log("VmCicerone.GetLinuxPackageInfo")
        if not self._matches(f) or not self.mgr.is_running() or not self._package_path(fpath):
            return failure(0, "Expected a local Debian package")
        r = self.mgr.exec_sync(["dpkg-deb", "-f", "--", fpath])
        if r.returncode != 0:
            return failure(0, r.stderr or "Invalid package")
        meta = {}
        for line in r.stdout.splitlines():
            if ":" in line and not line.startswith(" "):
                field, value = line.split(":", 1)
                meta[field.strip()] = value.strip()
        details = self.mgr.exec_sync(["stat", "-Lc", "%s", "--", fpath])
        if details.returncode or not details.stdout.strip().isdecimal():
            return failure(0, "Could not read package size")
        if not all(meta.get(key) for key in ("Package", "Version", "Architecture")):
            return failure(0, "Incomplete Debian package metadata")
        pkg_id = f"{meta['Package']};{meta['Version']};{meta['Architecture']};local"
        desc = meta.get("Description", "")
        return dbus.ByteArray(
            pb.f_bool_always(1, True)
            + pb.f_bytes(3, pkg_id)
            + pb.f_bytes(5, desc)
            + pb.f_bytes(6, meta.get("Homepage", ""))
            + pb.f_varint(7, int(details.stdout))
            + pb.f_bytes(8, desc.splitlines()[0] if desc else "")
        )

    @staticmethod
    def _package_path(path):
        return (path.startswith("/") and path.endswith(".deb") and "\0" not in path
                and all(part not in ("", ".", "..") for part in path[1:].split("/")))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def InstallLinuxPackage(self, req):
        f = pb.decode_fields(bytes(req))
        vm_name = pb.get_str(f, 1) or "termina"
        cname = pb.get_str(f, 2) or "penguin"
        owner = pb.get_str(f, 3) or self.state.get("owner_id", "")
        fpath = pb.get_str(f, 4)
        cmd_uuid = pb.get_str(f, 6)
        log("VmCicerone.InstallLinuxPackage")
        if not self._matches(f) or not self.mgr.is_running() or not self._package_path(fpath):
            return failure(1, "Expected a local Debian package")
        if not self._package_lock.acquire(blocking=False):
            return failure(2, "Another Debian package installation is active")

        def finish(error):
            self._package_lock.release()
            sig = (pb.f_bytes(1, vm_name) + pb.f_bytes(2, cname) + pb.f_bytes(3, owner)
                   + pb.f_varint(4, int(bool(error))) + pb.f_varint(5, 100)
                   + pb.f_bytes(6, error[:500]) + pb.f_bytes(7, cmd_uuid))
            self.InstallLinuxPackageProgress(dbus.ByteArray(sig))
            if not error and owner == self.state["owner_id"] and self.mgr.is_running():
                self.push_app_list(vm_name, cname, owner)
            return False

        def _worker():
            try:
                result = self.mgr.exec_sync(
                    ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "--", fpath],
                    as_root=True,
                )
                error = "" if result.returncode == 0 else (result.stderr or result.stdout or "apt-get install failed")
            except Exception as exc:
                error = str(exc) or "Debian stopped during installation"
            GLib.idle_add(finish, error)

        threading.Thread(target=_worker, daemon=True).start()
        return dbus.ByteArray(pb.f_varint(1, 0))

    @dbus.service.signal("org.chromium.VmCicerone", signature="ay")
    def FileWatchTriggered(self, data):
        pass

    def _file_watch(self, req, add):
        fields = pb.decode_fields(bytes(req))
        if not self._matches(fields) or not hasattr(self.mgr, "watch"):
            return failure(1, "No active Linux container")
        path = pb.get_str(fields, 4)
        notify = (lambda: self.FileWatchTriggered(dbus.ByteArray(req))) if add else None
        try:
            self.mgr.watch("" if path == "." else path, notify)
        except (ValueError, OSError) as exc:
            return failure(1, exc)
        return dbus.ByteArray(pb.f_varint(1, 2))

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def AddFileWatch(self, req):
        return self._file_watch(req, True)

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay")
    def RemoveFileWatch(self, req):
        return self._file_watch(req, False)

    @dbus.service.method("org.chromium.VmCicerone", in_signature="ay", out_signature="ay", sender_keyword="sender")
    def UpdateContainerDevices(self, req, sender=None):
        fields = pb.decode_fields(bytes(req))
        if not self._matches(fields) or not self.mgr.is_running():
            return failure(2, "Container not running")
        try:
            check_device_caller(self.bus, sender)
            check_primary(self.bus, self.state, pb.get_str(fields, 3))
        except (ValueError, dbus.DBusException) as exc:
            return failure(3, exc)
        response = pb.f_varint(1, 1)
        for entry in fields.get(4, []):
            update = pb.decode_fields(entry)
            device, action = pb.get_str(update, 1), pb.get_int(update, 2)
            result = 1  # NO_SUCH_VM_DEVICE
            if device == "MICROPHONE" and hasattr(self.mgr, "capture_active"):
                # The CRAS socket is bound at startup. Unloading a PulseAudio
                # module cannot revoke already opened recording connections.
                result = 0 if action == int(not self.mgr.capture_active) else 2
            response += pb.f_bytes(3, pb.f_bytes(1, device) + pb.f_varint(2, result))
        return dbus.ByteArray(response)


class SeneschalService(dbus.service.Object):
    def __init__(self, bus, mgr, state):
        super().__init__(bus, "/org/chromium/Seneschal")
        self.bus = bus
        self.mgr = mgr
        self.state = state

    @dbus.service.method("org.chromium.Seneschal", in_signature="ay", out_signature="ay")
    def SharePath(self, req):
        fields = pb.decode_fields(bytes(req))
        shared = pb.decode_fields(fields.get(2, [b""])[-1])
        relative = pb.get_str(shared, 1)
        location = pb.get_int(fields, 3)
        owner = pb.get_str(fields, 4)
        try:
            if pb.get_int(fields, 1) != 1 or relative.startswith("/") or ".." in relative.split("/"):
                raise ValueError("Invalid Linux share")
            if location == 8 and not relative:
                path = self.mgr.share_host_path("/usr/share/fonts", "fonts", writable=False)
            elif location == 5 and owner and owner == self.state["owner_id"]:
                check_primary(self.bus, self.state, owner)
                base = f"/home/user/{owner}/MyFiles"
                if not os.path.isdir(base):
                    base = f"/home/chronos/u-{owner}/MyFiles"
                source = os.path.join(base, relative) if relative else base
                if os.path.realpath(source) != source or not os.path.exists(source):
                    raise ValueError("Not a local MyFiles path")
                guest = "MyFiles/" + relative if relative else "MyFiles"
                path = self.mgr.share_host_path(source, guest, writable=bool(pb.get_int(shared, 2)))
            else:
                raise ValueError("Only explicitly shared MyFiles paths and fonts are supported")
            return dbus.ByteArray(pb.f_bool(1, True) + pb.f_bytes(2, path))
        except (OSError, ValueError, dbus.DBusException, subprocess.CalledProcessError) as exc:
            return dbus.ByteArray(pb.f_bytes(3, str(exc)))

    @dbus.service.method("org.chromium.Seneschal", in_signature="ay", out_signature="ay")
    def UnsharePath(self, req):
        fields = pb.decode_fields(bytes(req))
        if pb.get_int(fields, 1) != 1:
            return failure(0, "Invalid server")
        try:
            self.mgr.unshare_guest_path(pb.get_str(fields, 2))
            return dbus.ByteArray(pb.f_bool(1, True))
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            return failure(0, exc)


def main():
    if not os.path.isfile(os.path.join(os.path.dirname(__file__), "mapped.conf")):
        sys.exit("Mapped container service requires mapped.conf")
    if not os.path.exists("/dev/kvm"):
        subprocess.run(["mknod", "-m", "0600", "/dev/kvm", "c", "10", "232"], check=False)
    os.makedirs(TERMINA_DLC_ROOT, exist_ok=True)

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    mgr = MappedContainerManager()
    state = load_state(mgr)

    n_dlc = dbus.service.BusName("org.chromium.DlcService", bus)
    n_con = dbus.service.BusName("org.chromium.VmConcierge", bus)
    n_cic = dbus.service.BusName("org.chromium.VmCicerone", bus)
    n_sen = dbus.service.BusName("org.chromium.Seneschal", bus)

    dlc = DlcServiceProxy(bus, state)
    cic = VmCiceroneService(bus, mgr, state)
    con = VmConciergeService(bus, mgr, state, cic)
    sen = SeneschalService(bus, mgr, state)

    def session_changed(status):
        if status in ("stopping", "stopped"):
            con.active = False
            cic.terminals.clear()
            mgr.stop()

    bus.add_signal_receiver(session_changed, signal_name="SessionStateChanged",
                            dbus_interface="org.chromium.SessionManagerInterface",
                            bus_name="org.chromium.SessionManager")

    log("cros_containerd started on system D-Bus (DlcService, VmConcierge, VmCicerone, Seneschal)")
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
