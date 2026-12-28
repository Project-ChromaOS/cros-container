import grp
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import struct
import subprocess
import sys
import termios


def environment(username):
    return {
        "HOME": f"/home/{username}", "USER": username, "LOGNAME": username,
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG": "en_US.UTF-8", "TERM": "xterm-256color",
        "XDG_RUNTIME_DIR": "/run/user/1000", "XDG_SESSION_TYPE": "wayland",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "WAYLAND_DISPLAY": "wayland-0", "GDK_BACKEND": "wayland,x11",
        "QT_QPA_PLATFORM": "wayland;xcb", "MOZ_ENABLE_WAYLAND": "1",
        "ELECTRON_OZONE_PLATFORM_HINT": "auto",
    }


def run_shell(connection):
    data, descriptors, flags, address = socket.recv_fds(connection, 65536, 3)
    request = json.loads(data)
    command = request["command"] or ["/bin/bash", "--login"]
    directory = request["cwd"] or os.environ["HOME"]
    if directory.isdecimal():
        directory = f"/proc/{int(directory)}/cwd"
    try:
        os.chdir(directory)
    except OSError:
        os.chdir(os.environ["HOME"])
    if descriptors:
        if len(descriptors) != 3:
            raise ValueError("Invalid stdio")
        child = subprocess.Popen(command, stdin=descriptors[0], stdout=descriptors[1], stderr=descriptors[2])
        for descriptor in descriptors:
            os.close(descriptor)
        status = child.wait()
    else:
        child, master = os.forkpty()
        if not child:
            termios.tcsetwinsize(0, request["size"])
            os.execvp(command[0], command)
        socket.send_fds(connection, [f"tty:{child}".encode()], [master])
        os.close(master)
        status = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    connection.send(str(status if status >= 0 else 128 - status).encode())


def become_user():
    groups = [int(g) for g in Path("/run/cros/groups").read_text().split()]
    os.setgroups([*groups, 1000])
    os.setgid(1000)
    os.setuid(1000)
    os.chdir(os.environ["HOME"])


def serve(listener):
    become_user()
    subprocess.run(["dbus-daemon", "--session", "--address=" + os.environ["DBUS_SESSION_BUS_ADDRESS"],
                    "--fork"], check=True)
    if Path("/run/cras/.cras_socket").is_socket() and Path("/usr/bin/pulseaudio").is_file():
        try:
            subprocess.run(["pulseaudio", "--daemonize=yes", "--exit-idle-time=-1", "-n",
                            "-L", "module-alsa-sink device=cras sink_name=fydeos rate=48000 channels=2 tsched=0",
                            "-L", "module-native-protocol-unix", "-L", "module-suspend-on-idle timeout=3"],
                           check=True, timeout=8)
        except (subprocess.SubprocessError, OSError) as exc:
            print(f"Debian playback unavailable: {exc}", flush=True)
        else:
            if Path("/run/cros/microphone").is_file():
                try:
                    subprocess.run(["pactl", "load-module", "module-alsa-source", "device=cras",
                                    "source_name=fydeos_mic", "rate=48000", "channels=2", "tsched=0"],
                                   check=True, timeout=8)
                    subprocess.run(["pactl", "set-default-source", "fydeos_mic"], check=True, timeout=3)
                except (subprocess.SubprocessError, OSError) as exc:
                    print(f"Debian microphone unavailable: {exc}", flush=True)
    listener.listen(8)
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    while True:
        with listener.accept()[0] as connection:
            peer = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", peer)[1] != 1000 or os.fork():
                continue
            listener.close()
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
            try:
                run_shell(connection)
            finally:
                os._exit(0)


def main(username):
    if os.getpid() != 1 or os.getuid() != 0 or Path("/.old_root/etc").exists():
        raise RuntimeError("Expected an isolated container")
    try:
        account = pwd.getpwuid(1000)
    except KeyError:
        try:
            grp.getgrgid(1000)
        except KeyError:
            try:
                grp.getgrnam(username)
                group = "cros-user"
            except KeyError:
                group = username
            subprocess.run(["groupadd", "-g", "1000", group], check=True)
        subprocess.run(["useradd", "-m", "-u", "1000", "-g", "1000", "-G", "sudo", "-s", "/bin/bash", username],
                       check=True)
        account = pwd.getpwuid(1000)
    if account.pw_name != username or account.pw_dir != f"/home/{username}":
        raise ValueError("Unexpected Debian user")
    sudoers = Path("/etc/sudoers.d/cros-user")
    sudoers.write_text(f"{username} ALL=(ALL) NOPASSWD:ALL\n")
    sudoers.chmod(0o440)
    subprocess.run(["dbus-daemon", "--system", "--fork"], check=True)
    os.environ.clear()
    os.environ.update(environment(username))
    endpoint = Path("/run/terminal/shell")
    endpoint.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    listener.bind(str(endpoint))
    os.chown(endpoint, 0, 1000)
    endpoint.chmod(0o660)
    server = os.fork()
    if not server:
        serve(listener)
        return
    listener.close()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    while True:
        child, status = os.wait()
        if child == server:
            sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "exec":
        os.environ.clear()
        os.environ.update(environment(pwd.getpwuid(1000).pw_name))
        become_user()
        os.execvp(sys.argv[2], sys.argv[2:])
    main(sys.argv[1])
