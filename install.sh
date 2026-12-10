#!/usr/bin/env bash
set -euo pipefail

# Install cros-container onto a running FydeOS / ChromiumOS host (or mounted rootfs+state)
ROOTFS="${1:-/}"
STATEFS="${2:-/mnt/stateful_partition}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

install -d "$ROOTFS/etc/init" "$ROOTFS/etc/dbus-1/system.d" \
  "$ROOTFS/opt/google/dlc/termina-dlc/package" "$ROOTFS/usr/bin" \
  "$STATEFS/dev_image/bin" "$STATEFS/dev_image/lib/cros-container/guest"

cp -a "$SCRIPT_DIR/upstart/"* "$ROOTFS/etc/init/"
cp -a "$SCRIPT_DIR/dbus/"* "$ROOTFS/etc/dbus-1/system.d/"
cp -a "$SCRIPT_DIR/dlc/termina-dlc/package/"* "$ROOTFS/opt/google/dlc/termina-dlc/package/"
cp -a "$SCRIPT_DIR/bin/vsh" "$ROOTFS/usr/bin/vsh"
chmod 4755 "$ROOTFS/usr/bin/vsh"
cp -a "$SCRIPT_DIR/bin/cros-container-bootstrap" "$STATEFS/dev_image/bin/"
chmod 0755 "$STATEFS/dev_image/bin/cros-container-bootstrap"
cp -a "$SCRIPT_DIR/lib/cros-container/"* "$STATEFS/dev_image/lib/cros-container/"
if [[ -f "$SCRIPT_DIR/guest/xwayland-run" ]]; then
  cp -a "$SCRIPT_DIR/guest/xwayland-run" "$STATEFS/dev_image/lib/cros-container/guest/xwayland-run"
  chmod 0755 "$STATEFS/dev_image/lib/cros-container/guest/xwayland-run"
fi

echo "Installed cros-container into ROOTFS=$ROOTFS STATEFS=$STATEFS"
