#!/usr/bin/env bash
# Install the firmware image and register the kernel module with DKMS.
# The module loads the firmware itself; nothing else runs when a device is connected.
set -Eeuo pipefail
KERNEL_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
DEST=/opt/cancasexl-autostart
FIRMWARE_DIR=/lib/firmware/cancasexl
die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 ]] || die 'Run with sudo bash kernel/install-autostart.sh /path/to/vcasexl.sys.'
[[ $# -le 1 ]] || die 'Optionally specify one SYS or BIN file.'
FIRMWARE_INPUT=${1:-"$KERNEL_DIR/firmware/cancasexl-8.7.16.bin"}
[[ -f $FIRMWARE_INPUT ]] || die 'Firmware missing; supply a SYS or verified BIN file.'
[[ -d /run/systemd/system ]] || die 'A running systemd instance is required.'
for tool in grep ip dkms cmp cc make modinfo depmod modprobe rmmod systemctl udevadm install readlink; do
    command -v "$tool" >/dev/null || die "Missing tool: $tool"
done
[[ -d /lib/modules/$(uname -r)/build ]] || die 'Install matching linux-headers.'
if [[ -e /usr/local/bin/cancasexl-info || -L /usr/local/bin/cancasexl-info ]]; then
    [[ -L /usr/local/bin/cancasexl-info && $(readlink /usr/local/bin/cancasexl-info) == "$DEST/cancasexl-info" ]] || die 'Refusing to overwrite unmanaged /usr/local/bin/cancasexl-info.'
fi
# Diagnose the common fresh-host dependency before any installed state changes.
printf '#include <openssl/evp.h>\n' | cc -x c -E - >/dev/null 2>&1 ||
    die 'OpenSSL development headers missing. Ubuntu/Debian: sudo apt install libssl-dev'
# Build the image tool before any installed state is changed.
cc -std=c11 -O2 -Wall -Wextra -Werror "$KERNEL_DIR/autostart/firmware.c" -lcrypto -o "$KERNEL_DIR/autostart/firmware"
cc -std=c11 -O2 -Wall -Wextra -Werror "$KERNEL_DIR/autostart/report-export.c" -o "$KERNEL_DIR/autostart/report-export"
"$KERNEL_DIR/autostart/firmware" --check "$FIRMWARE_INPUT"
# Update only with the Vector physically disconnected: the module of the
# previous version is unloaded and, up to 0.1.23, a service owned the device.
for dev in /sys/bus/usb/devices/*; do
    if [[ -f $dev/idVendor && -f $dev/idProduct ]] &&
       [[ $(<"$dev/idVendor") == 1248 && $(<"$dev/idProduct") == 1001 ]]; then
        die 'Unplug all CANcase XL devices before installation/update. Other CAN adapters may remain connected.'
    fi
done
[[ ! -L $DEST ]] || die 'Installation destination must not be a symbolic link.'
if [[ -e $DEST && ! -f $DEST/.cancasexl-managed ]]; then
    die 'Destination exists without the installer marker; refusing to overwrite.'
fi
[[ ! -L $FIRMWARE_DIR ]] || die 'Firmware directory must not be a symbolic link.'
# An earlier manual insmod need not have an entry in modules.dep yet.
# rmmod addresses the loaded module directly; never force removal.
if [[ -d /sys/module/cancasexl ]]; then rmmod cancasexl; fi
# Parts of the usbfs firmware handoff up to 0.1.23. Remove the trigger first.
rm -f /etc/udev/rules.d/80-cancasexl-kernel.rules
udevadm control --reload-rules
if systemctl list-units --all --no-legend 'cancasexl-prepare@*' | grep -Eq 'activating|deactivating'; then
    die 'A firmware preparation of the previous version is still running. Retry after completion.'
fi
systemctl stop cancasexl-resume.service 2>/dev/null || true
rm -f /usr/lib/systemd/system-sleep/cancasexl /run/cancasexl-suspended \
      /etc/systemd/system/cancasexl-prepare@.service /etc/systemd/system/cancasexl-resume.service \
      "$DEST/prepare.sh" "$DEST/resume.sh" "$DEST/firmware" "$DEST/cancasexl-8.7.16.bin"
systemctl daemon-reload
systemctl reset-failed 'cancasexl-prepare@*' 2>/dev/null || true
install -d -m 0755 "$DEST/lib/cancasexl" "$FIRMWARE_DIR" /etc/modprobe.d
install -m 0644 /dev/null "$DEST/.cancasexl-managed"
bash "$KERNEL_DIR/install-dkms.sh"
install -m 0755 "$KERNEL_DIR/autostart/report-export" "$DEST/report-export"
install -m 0755 "$KERNEL_DIR/autostart/cancasexl-info" "$DEST/cancasexl-info"
install -d -m 0755 /usr/local/bin
ln -sfn "$DEST/cancasexl-info" /usr/local/bin/cancasexl-info
# Validate/extract before replacing the installed image; no SYS needed at runtime.
FIRMWARE_STAGE=$(mktemp -d "$FIRMWARE_DIR/.stage.XXXXXX")
trap 'rm -f "$FIRMWARE_STAGE/runtime.bin"; rmdir "$FIRMWARE_STAGE" 2>/dev/null || true' EXIT
"$KERNEL_DIR/autostart/firmware" --extract "$FIRMWARE_INPUT" "$FIRMWARE_STAGE/runtime.bin"
chmod 0644 "$FIRMWARE_STAGE/runtime.bin"
mv -f -- "$FIRMWARE_STAGE/runtime.bin" "$FIRMWARE_DIR/cancasexl-8.7.16.bin"
rmdir "$FIRMWARE_STAGE"
trap - EXIT
install -m 0644 "$KERNEL_DIR/autostart/cancasexl-autostart.conf" /etc/modprobe.d/
# The managed file is now installed; inspect merged options from every kmod
# source before loading. Additional files must never silently override defaults.
bash "$KERNEL_DIR/check-module-options.sh"
# Verify actual loaded values too: kernel command-line options or install rules
# may not be represented by the options lines returned by --showconfig.
modprobe cancasexl
option_mismatch=0
for item in isolate_can_errors:N diagnose_channel:0; do
    key=${item%%:*}
    expected=${item#*:}
    value=$(cat "/sys/module/cancasexl/parameters/$key" 2>/dev/null) || value=unavailable
    if [[ $value != "$expected" ]]; then
        printf 'Error: Loaded cancasexl parameter %s=%s; expected %s.\n' \
            "$key" "$value" "$expected" >&2
        option_mismatch=1
    fi
done
modprobe -r cancasexl
(( option_mismatch == 0 )) || die 'Loaded module options differ from installer defaults. Check modprobe configuration, install rules and /proc/cmdline; rerun after correction.'
printf 'Module options verified: isolate_can_errors=N diagnose_channel=0\n'
printf '\nInstalled. Connect the CANcase XL now: the module loads the firmware.\n'
printf 'Status: sudo dmesg | grep -i cancasexl\n'
printf 'Interfaces: ip -details link show type can\n'
printf 'Both Vector channels initially remain DOWN. See README.md.\n'
printf 'DKMS configured: rebuild on kernel updates with matching headers.\n'
printf 'Check: dkms status -m cancasexl; modinfo -n cancasexl\n'
