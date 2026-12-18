#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-PackageHomePage: https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware
# SPDX-FileCopyrightText: Copyright (c) 2026 @creat3dworld

# Build the sudo shim (issue #783) and install it as /usr/bin/sudo in the
# firmware rootfs: owner root, group lava, mode 4750, so only root and the
# Moonraker service account can run it.
#
# The shim is a compiled binary, not a script: Moonraker runs as the
# unprivileged `lava` user and a shell script cannot be setuid, so only a
# setuid-root binary can perform the reboot(2) syscall. The shim then sets
# its real uid to root too: BusyBox drops to the real uid before running
# reboot/poweroff/halt (see src/sudo-shim.c). It is statically
# linked so it has no runtime dependency on the target's libc version.
#
# Cross compiler: aarch64-linux-gnu-gcc from the dev image (see
# .github/dev/Dockerfile), the same toolchain the toolhead-simulator
# overlay already uses. SUDO_SHIM_CC overrides it for local testing
# (e.g. SUDO_SHIM_CC=gcc builds a host binary for the harness).

if [[ -z "$CREATE_FIRMWARE" ]]; then
  echo "Error: This script should be run within the create_firmware.sh environment."
  exit 1
fi

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <rootfs-dir>"
  exit 1
fi

set -eo pipefail

CUR_DIR="$(realpath "$(dirname "$0")")"
CC="${SUDO_SHIM_CC:-aarch64-linux-gnu-gcc}"

if ! command -v "$CC" >/dev/null 2>&1; then
  echo "Error: cross compiler '$CC' not found (expected in the dev image)."
  exit 1
fi

# The shim allows uid SERVICE_UID and is installed with group SERVICE_GID.
# Both must match the `lava` account in this rootfs.
SERVICE_UID=1000
SERVICE_GID=1000
if ! grep -q "^lava:[^:]*:${SERVICE_UID}:${SERVICE_GID}:" "$1/etc/passwd"; then
  echo "Error: rootfs has no lava account with uid ${SERVICE_UID} and gid ${SERVICE_GID}."
  exit 1
fi
if ! grep -q "^lava:[^:]*:${SERVICE_GID}:" "$1/etc/group"; then
  echo "Error: rootfs has no lava group with gid ${SERVICE_GID}."
  exit 1
fi

BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT

echo ">> Building sudo shim with $CC..."
"$CC" -O2 -Wall -Wextra -Werror -static \
  -DSUDO_SHIM_SERVICE_UID="$SERVICE_UID" \
  -o "$BUILD_DIR/sudo-shim" \
  "$CUR_DIR/../src/sudo-shim.c"

echo ">> Installing sudo shim as /usr/bin/sudo (setuid root, group lava)..."
install -d "$1/usr/bin"
# chmod after chown: changing ownership clears the setuid bit
install -m 0750 -o root -g "$SERVICE_GID" "$BUILD_DIR/sudo-shim" "$1/usr/bin/sudo"
chmod 4750 "$1/usr/bin/sudo"

echo ">> Validating installed shim..."
test -x "$1/usr/bin/sudo"
MODE="$(stat -c '%a %u %g' "$1/usr/bin/sudo")"
if [[ "$MODE" != "4750 0 $SERVICE_GID" ]]; then
  echo "Error: /usr/bin/sudo has wrong mode/owner: $MODE (expected 4750 0 $SERVICE_GID)."
  exit 1
fi
file "$1/usr/bin/sudo" | grep -q "ELF" || {
  echo "Error: /usr/bin/sudo is not an ELF binary."
  exit 1
}

echo ">> sudo shim installed successfully."
