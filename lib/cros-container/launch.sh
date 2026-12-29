#!/bin/bash
set -euo pipefail
runtime=/run/cros-container
base=/run/cros-debian13
root=$runtime/root
source_dir=$(dirname "$0")
mode=$1
username=$2
shift 2

bind_file() {
    touch "$2"
    mount --bind "$1" "$2"
}

if [[ $mode == host ]]; then
    mount -t tmpfs -o mode=755,nosuid,nodev tmpfs "$runtime/work"
    work=$runtime/work
    mount --bind /mnt/stateful_partition/debian13/rootfs "$base"
    mount -o remount,bind,exec,suid,nodev "$base"
    mkdir -p "$work"/{dev,sys,services}
    mount -t tmpfs -o mode=755,nosuid,noexec tmpfs "$work/dev"
    mkdir -p "$work"/dev/{dri,pts,shm,bus/usb}
    mount --bind "$runtime/usb" "$work/dev/bus/usb"
    printf '%s\n' "${CROS_DEVICE_GROUPS:-}" >"$work/services/groups"
    devices=(null zero full random urandom tty)
    if [[ -n ${CROS_RENDER_NODE:-} ]]; then
        [[ $CROS_RENDER_NODE =~ ^renderD[0-9]+$ ]]
        devices+=("dri/$CROS_RENDER_NODE")
    fi
    for device in "${devices[@]}"; do
        if [[ -c /dev/$device ]]; then bind_file "/dev/$device" "$work/dev/$device"; fi
    done
    ln -s pts/ptmx "$work/dev/ptmx"
    ln -s /proc/self/fd "$work/dev/fd"
    ln -s fd/0 "$work/dev/stdin"
    ln -s fd/1 "$work/dev/stdout"
    ln -s fd/2 "$work/dev/stderr"
    mount --bind /sys "$work/sys"
    mount -o remount,bind,ro,nodev,nosuid,noexec "$work/sys"
    if [[ -S /run/chrome/wayland-0 ]]; then bind_file /run/chrome/wayland-0 "$work/services/wayland-0"; fi
    if [[ -S /run/cras/.cras_playback ]]; then
        audio=/run/cras/.cras_playback
        if [[ ${CROS_CAPTURE:-0} == 1 && -S /run/cras/vms/plugin/unified/.cras_socket ]]; then
            audio=/run/cras/vms/plugin/unified/.cras_socket
            touch "$work/services/microphone"
        fi
        bind_file "$audio" "$work/services/.cras_socket"
        bind_file /usr/lib64/libcras.so "$work/services/libcras.so"
        bind_file /usr/lib64/alsa-lib/libasound_module_pcm_cras.so "$work/services/libasound_module_pcm_cras.so"
    fi
    bind_file "$source_dir/guest/sftp-server" "$work/services/sftp-server"
    bind_file "$source_dir/guest/session.py" "$work/services/session.py"
    bind_file "$source_dir/desktop.py" "$work/services/desktop.py"
    touch "$work/inside"
    exec unshare "$@" --mount --propagation slave --pid --uts --ipc --fork --kill-child=KILL \
        /bin/bash "$0" guest "$username"
fi

work=$runtime/work
[[ -f $work/inside && $$ == 1 && $(id -u) == 0 ]]
hostname penguin
mount --bind "$base" "$root"
cd "$root"
for path in dev proc sys tmp run mnt etc .old_root; do
    [[ -d $path && ! -L $path ]]
done
[[ -f etc/resolv.conf && ! -L etc/resolv.conf ]]
mount --rbind "$work/dev" dev
mount -t devpts -o newinstance,ptmxmode=0666,mode=0620,gid=5 devpts dev/pts
mount -t tmpfs -o mode=1777,nodev,nosuid tmpfs dev/shm
mount --bind "$work/sys" sys
mount -t proc -o nodev,nosuid,noexec proc proc
mount -t tmpfs -o mode=1777,nodev,nosuid tmpfs tmp
mount -t tmpfs -o mode=755,nodev,nosuid tmpfs run
mkdir -p run/{dbus,user/1000,cras,cros,terminal} tmp/.X11-unix mnt/chromeos
chmod 1777 tmp/.X11-unix
chmod 0700 run/user/1000
chown 1000:1000 run/user/1000
ln -s /run/user/1000 tmp/runtime-1000
mount --rbind "$work/services" run/cros
if [[ -x usr/lib/openssh/sftp-server ]]; then mount --bind usr/lib/openssh/sftp-server run/cros/sftp-server; fi
mount --bind "$runtime/terminal" run/terminal
mount --bind "$runtime/resolv.conf" etc/resolv.conf
mount --rbind "$runtime/shared" mnt/chromeos
ln -s /run/cros/wayland-0 run/user/1000/wayland-0
ln -s /run/cros/.cras_socket run/cras/.cras_socket
pivot_root . .old_root
cd /
/usr/bin/umount -l /.old_root
exec /usr/bin/python3 -I /run/cros/session.py "$username"
