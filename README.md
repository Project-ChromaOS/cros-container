# cros-container

[![CI](https://github.com/Project-ChromaOS/cros-container/actions/workflows/ci.yml/badge.svg)](https://github.com/Project-ChromaOS/cros-container/actions/workflows/ci.yml)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-blue.svg)](LICENSE)
![Arch: ARM64](https://img.shields.io/badge/Arch-ARM64-informational)

**Native `pivot_root` + namespace Linux container daemon replacing `crosvm` / Termina VM for ChromiumOS & FydeOS on ARM64 hardware.**

Part of [**Project ChromaOS**](https://github.com/Project-ChromaOS) · [**Docs**](https://github.com/Project-ChromaOS/docs/blob/main/04-containers-and-arc.md)

```mermaid
flowchart LR
  Chrome["ChromeOS Settings / Launcher / Terminal"] -->|D-Bus| Daemon["cros_containerd.py (DlcService, Concierge, Cicerone, Seneschal)"]
  Daemon -->|unshare + pivot_root| Guest["Debian 13 ARM64 (/mnt/stateful_partition/debian13)"]
  HostGPU["Host /dev/dri + /run/chrome/wayland-0 + CRAS"] -->|bind mount + dynamic GID/ICD| Guest
  Guest --> Wayland["Native Wayland Apps"]
  Guest --> X11["xwayland-run (Xwayland + openbox) -> Wine/Proton/Steam"]
```

## Why `cros-container`?

On many unlocked Android devices running mainline-based kernels, `crosvm` / KVM (`protected KVM` or `gunyah`) is unavailable, unstable, or forces software/virtualized GPU overhead. **`cros-container`** implements ChromeOS's native D-Bus control plane (`DlcService` proxy, `VmConcierge`, `VmCicerone`, `Seneschal`, `vsh`) directly in a lightweight host daemon backed by `unshare` + `pivot_root` namespaces — giving native host GPU acceleration (Vulkan/Mesa/Wayland/Xwayland), zero VM RAM tax, and full ChromeOS Launcher / Terminal / `.deb` integration.

## Key Features

- **Zero-config Debian 13 (`trixie`) ARM64 Auto-Bootstrap**: Clicking *Turn on Linux* in ChromeOS Settings automatically downloads the official LXC Debian 13 ARM64 rootfs (`images.linuxcontainers.org` / TUNA mirror) and configures Wayland, PulseAudio/CRAS, Mesa Vulkan/EGL, and `chronos` sudoer user.
- **Portable Hardware & GPU Discovery**: Automatically probes host device GIDs (`video`, `audio`, `input`, `uinput`, `hidraw`, `dri`) and container Vulkan ICD manifests (`freedreno`, `panfrost`, `lavapipe`, etc.) with zero board-specific hardcoding.
- **Native Wayland + Xwayland Integration**: Seamless desktop `.desktop` icon synchronization, MyFiles sharing (`Seneschal`), `.deb` GUI installer (`InstallLinuxPackage`), and `xwayland-run` routing for Wine/Proton/Steam workloads.

## Mapped Debian mode

FydeOS Pi 5 R150 supports a separate deployment mode. Skip the generic installer below for mapped images. The image builder installs the bridge, a non-setuid `vsh`, the guest helpers and a checksummed Debian 13 ARM64 archive in ROOT-A. The presence of `/usr/lib/cros-container/mapped.conf` selects this backend. Only the Debian data, installation state and lock are persisted under `/mnt/stateful_partition/debian13`. Use `sudo /usr/bin/cros-container-bootstrap --status` for inspection. First setup belongs in the primary user's Linux development environment settings, with the host online, not in a root shell.

The daemon provides the R150 Termina lifecycle and forwards other DLC requests to the original DLC service. A compatibility device node satisfies the browser's path check; it does not enable KVM. Only the default VM and container are supported. Guest root maps to host UID 3000000, ordinary UID 1000 is shared for desktop integration. The guest has private PID, mount, user, IPC and UTS namespaces, a private D-Bus and a small device set. It shares the host kernel and network. Its storage is **not** the per-user encrypted home or a VM security boundary. Only run trusted software. Removal retires an existing rootfs by renaming it, rather than erasing the user's files; this does not reclaim disk space.

Linux files use the host's sshfs client and a container-user SFTP server over local-only vsock. Explicit MyFiles mounts are separate from Linux files. The desktop path uses native Wayland or authenticated Xwayland. VM resizing and backups via the VM export/import UI are not implemented.

CRAS defaults to playback only. Enable Linux microphone access in Settings and restart Linux. The guest exposes the PulseAudio source `fydeos_mic` only when the VM request permits capture, the container has not disabled it, and the unified CRAS endpoint is available. Restart Linux after changing access; an existing connection cannot be switched in place.

Share a USB device through Chrome's Linux settings. Only the selected usbfs node is exposed to the default container user; hubs and unrelated devices stay hidden. This supports applications that use libusb. It does not create guest serial or block devices. With CONFIG_USBFS_LEASE, Concierge retains the host descriptor and guest port while Cicerone grants the container a revocable node. Unsharing invalidates open guest handles and cancels outstanding I/O. A container restart requires a fresh grant to the retained port. Stopping the VM drops both microphone permission and all USB ports.

An image may supply a trusted, read-only `/usr/lib/cros-container/mapped-devices.json` in its device overlay. The optional `render_node` names one DRM render device, such as `renderD130`. The optional `groups` array lists the host service GIDs that must map directly for the guest desktop user. Verify each group against the target image. Omit the file for no render device and no additional shared groups. Run full-image tests in an isolated test environment without live user data.

The mapped launch path is in [launch.sh](lib/cros-container/launch.sh). It bind-mounts the Debian tree and selected host resources in separate mount namespaces. After `pivot_root . .old_root` it changes to `/` and detaches `/.old_root` before starting [session.py](guest/session.py) as PID 1. This changes the container's root mount, not the host's root or boot partition. QEMU is used only for release tests, not on the tablet.

On a ROOT-A-only upgrade, the old bootstrap executable may still exist in STATE. The [mapped Upstart job](mapped/cros-container.conf) temporarily covers it with the current executable. Since v57, stopping the job also stops a remaining container or share via `--stop` (without bootstrapping), then unmounts the matching file bind before the OS releases `/usr/local`. This leaves the old file intact. Use the normal Chrome Linux shutdown action for everyday use.

## Quick Install / Usage (generic mode only)

```bash
# Install onto a live FydeOS/ChromiumOS root (with rootfs remounted rw)
sudo bash install.sh / /mnt/stateful_partition

# Or pre-bootstrap Debian 13 rootfs manually / offline
sudo /usr/local/bin/cros-container-bootstrap --start
# Or from a local tarball:
sudo /usr/local/bin/cros-container-bootstrap --tarball /path/to/rootfs.tar.xz --start

# Inspect status or restart container anchor cleanly
sudo /usr/local/bin/cros-container-bootstrap --status
sudo /usr/local/bin/cros-container-bootstrap --restart
```

## X11 / Gaming Bridge (`xwayland-run`)

For legacy X11 apps, Wine/Proton games, or Steam inside the container that benefit from an isolated Xwayland display (`:10..:49`) with `openbox`:

```bash
xwayland-run steam
# or explicit resolution
XWL_GEOM=1920x1200 xwayland-run glxgears
```

`cros-container` installs `/usr/local/bin/xwayland-run` automatically both during `bootstrap_rootfs()` and in `ensure_mounts()` for pre-baked rootfs images.

## Verification

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh && sh -n guest/xwayland-run
```

## Community

- **QQ Group (交流群)**: `1092274657`


### Backend selection

The default Upstart job still runs the original daemon under
`/usr/local/lib/cros-container`. It accepts existing installations with
`/bin/bash` and uses the original DNS servers when the host has only a local
stub or no usable resolver. The default service does not depend on a primary
session lookup.

Only the mapped image recipe installs `mapped/cros_containerd.py` as
`/usr/lib/cros-container/cros_containerd.py` alongside `mapped.conf` and the
mapped job. This daemon requires the marker and enforces session ownership
and restricted MyFiles and font sharing. The mapped manager checks the
installation marker and complete guest program set before starting.
