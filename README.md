# cros-container

[![CI](https://github.com/Project-ChromaOS/cros-container/actions/workflows/ci.yml/badge.svg)](https://github.com/Project-ChromaOS/cros-container/actions/workflows/ci.yml)
[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)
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

## Quick Install / Usage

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
xwayland-run -w 1920 -h 1200 glxgears
```

`cros-container` installs `/usr/local/bin/xwayland-run` automatically both during `bootstrap_rootfs()` and in `ensure_mounts()` for pre-baked rootfs images.

## Verification

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh && sh -n guest/xwayland-run
```

## Community

- **QQ Group (交流群)**: `1092274657`
