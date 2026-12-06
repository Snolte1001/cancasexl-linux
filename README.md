# CANcase XL Linux driver

Experimental native SocketCAN driver for the Vector CANcase XL (USB 1248:1001).
Kernel module version: **0.2.0**. Firmware: **8.7.16**.

## Branches

- `main`: kernel driver, C firmware loader, installation support and documentation.
- `testing`: the same driver plus Python hardware tests and development support.


## For more details, see the Main Branch! 

## CAN error policies

Version 0.1.19 adds continuing CAN error handling and a selectable restrictive fallback. See [ERROR_MODES.md](ERROR_MODES.md). Hardware validation is pending; main remains at 0.1.16.


Bus-off reporting and SocketCAN restart support are implemented in 0.1.19. Hardware restart validation is pending; see [ERROR_MODES.md](ERROR_MODES.md).

## Module option conflicts

The installer checks `modprobe --showconfig` after installing its managed
configuration and before loading the module. It rejects conflicting repeated
options or overrides of `isolate_can_errors=0` and `diagnose_channel=0`.
Equivalent boolean values such as 0/N and 1/Y are accepted.
It lists configuration source lines so additional files can be corrected manually.
External configuration files are never automatically deleted or rewritten.

After loading, the installer also checks the two actual sysfs parameter values
and unloads the module again. A mismatch stops installation
without printing success; inspect additional modprobe files, install rules and
kernel command-line options. Earlier installation steps may already have completed;
resolve the conflict and rerun the installer before reconnecting devices.

Up to 0.1.23 the managed options also contained `managed_handoff=1`. That
parameter no longer exists.

## Transport fault diagnostics (0.1.20)

Fatal transport/protocol faults now log their origin before the existing
device-wide stop. Messages distinguish USB RX/TX status and actual length,
an empty successful RX transfer, invalid RX block layout, invalid CAN record
fields, and mismatched TX receipts. Receipt diagnostics compare identifiers,
lengths and payload equality without dumping payload bytes. Partial RX timeouts
retain their original USB status in parser-failure messages.

This is a diagnostic change, not a transport recovery fix. Failure policy,
normal polling, CAN error handling and bus-off restart behavior are unchanged.
No additional module option is needed. Normal traffic does not produce these
new messages.

After installing, reconnect the device during a maintenance window and verify:
```sh
cat /sys/module/cancasexl/version
```
The loaded version must match the installed package version. Reapply the required channel bitrates and
bring the interfaces up before resuming traffic.

After a failure, save the surrounding kernel messages locally:
```sh
sudo journalctl -k -b --since '10 minutes ago' --no-pager
```
Include the diagnostic lines preceding `transport/protocol fault`.
Do not commit hardware logs to this repository.

Synthetic RX transport/parser checks:
```sh
python3 tests/test_rx_diagnostics.py
```
These compile the actual RX functions with a USB stub using `cc`. They do not
replace building the complete module against the target kernel or hardware tests.

## Classical CAN raw DLC (0.1.21)

The USB record DLC field accepts values 0..15. DLC 9..15 represents eight
payload bytes, not a malformed record. RX copies, byte statistics and TX
receipt comparisons use bounded data lengths. Values above 15 remain errors.

Both channels support the standard optional `cc-len8-dlc` control mode.
With the mode off (default), DLC 9..15 is received as length 8 and TX uses
the normal length. With the mode on, SocketCAN preserves DLC 9..15 in
`can_frame.len8_dlc` and uses it for transmission when `len == 8`.
RTR frames carry no payload; their requested length is capped at 8 and the
raw DLC follows the same control-mode rules. TX receipts must match the
actual transmitted DLC, including when two DLC values map to length 8.

Example (substitute your serial number):
```sh
sudo ip link set can051969_1 down
sudo ip link set can051969_1 type can bitrate 500000 cc-len8-dlc on
sudo ip link set can051969_1 up
candump -8 can051969_1
```

Use an external CAN sender on a terminated test bus. Send Classical CAN ID
0x621 with eight bytes, first with DLC 8 and then DLC 15. Verify both arrive,
the raw DLC is visible, and the channel remains ERROR-ACTIVE. Repeat on the
other channel. Test DLC 0..15, standard/extended IDs, RTR and Linux TX before
promoting this change to main.

Windows CAN/USB comparison confirmed raw DLC 8 and 15 in TX, RX and TX
receipt records. Linux hardware validation remains pending. No capture files
are stored in the repository.

Run `python3 tests/test_classic_dlc.py` for 256 synthetic RX/echo combinations
covering both channels, control mode on/off, standard/extended IDs, data/RTR
and DLC 0..15, plus rejection of all byte values above 15.

## Bit timing and listen-only (0.1.23)

### Bit timing

Each channel accepts any Classical CAN bit timing within the SJA1000 limits
instead of four fixed bit rates: TSEG1 1..16, TSEG2 1..8, SJW 1..4, prescaler
1..64, 5 kbit/s to 1 Mbit/s. The CAN core calculates with a clock of 8 MHz:
the oscillator runs at 16 MHz and one time quantum is 2 * BRP / 16 MHz.
`ip link` calculates the timing from `bitrate` with optional `sample-point`
and `sjw`, or takes `tq`, `prop-seg`, `phase-seg1`, `phase-seg2` and `sjw`
directly. The firmware receives bit rate, TSEG1, TSEG2 and SJW and derives the
prescaler. The CAN core refuses settings outside the limits before they reach
the device.

**Changed default:** `bitrate N` alone now selects the timing calculated by the
kernel, with SJW 1:

| Bit rate | TSEG1 | TSEG2 | Sample point |
|---|---|---|---|
| 5 kbit/s | 16 | 8 | 68 % (SJW 4) |
| 10 kbit/s to 500 kbit/s | 13 | 2 | 87.5 % |
| 800 kbit/s | 7 | 2 | 80 % |
| 1 Mbit/s | 5 | 2 | 75 % |

Up to 0.1.22 the driver used fixed profiles: 125 kbit/s, 250 kbit/s and
1 Mbit/s with TSEG1 5, TSEG2 2, SJW 2 (75 %), 500 kbit/s with TSEG1 4, TSEG2 3,
SJW 1 (62.5 %). They remain selectable while the interface is DOWN:

```sh
sudo ip link set can123456_1 type can tq 1000 prop-seg 2 phase-seg1 3 phase-seg2 2 sjw 2  # 125 kbit/s
sudo ip link set can123456_1 type can tq 500 prop-seg 2 phase-seg1 3 phase-seg2 2 sjw 2   # 250 kbit/s
sudo ip link set can123456_1 type can tq 250 prop-seg 1 phase-seg1 3 phase-seg2 3 sjw 1   # 500 kbit/s
sudo ip link set can123456_1 type can tq 125 prop-seg 2 phase-seg1 3 phase-seg2 2 sjw 2   # 1 Mbit/s
```

`ip -details link show can123456_1` prints the limits and the active timing.

### Listen-only

`listen-only on` selects output mode 2 of firmware command 0x1c: the
transmitter is off, the channel neither acknowledges nor transmits. Mode 1 is
normal operation. The firmware refuses modes 0 and 3. Transmit requests on a
listening channel are dropped and counted in `tx_dropped`.

```sh
sudo ip link set can123456_1 down
sudo ip link set can123456_1 type can bitrate 500000 listen-only on
sudo ip link set can123456_1 up
```

While no other node acknowledges, the sender repeats its frame. Measured: the
first 16 attempts arrive as error frames (sender error-active), every later
attempt arrives as a received frame (sender error-passive). The listening
channel stays ERROR-ACTIVE with both error counters at 0.

### Installer

`kernel/install-dkms.sh` removes the older DKMS versions and source trees it
recorded in `/opt/cancasexl-autostart/dkms-versions`, after the new version is
installed. DKMS would otherwise rebuild every registered version after a kernel
update. Versions and source trees not recorded there stay.

### Validation

Hardware: one CANcaseXL with firmware 8.7.16 and CANpiggy 251mag on both
channels, kernel 6.18 on arm64, two channels of a Vector VN1630A as foreign
controller on the same bus. `tools/bittiming_listen_test.py`: 366 checks,
0 failed.

- Bit rates 5000, 10000, 20000, 33333, 50000, 62500, 83333, 100000, 125000,
  250000, 500000, 800000 and 1000000 bit/s: each channel against the foreign
  controller, 20 mixed frames in each direction, no error frames, both sides
  ERROR-ACTIVE with error counters 0.
- Explicit timing at 500 kbit/s with sample points 62.5 %, 75 %, 80 % and
  87.5 %, the four former fixed profiles, TSEG1 16, TSEG2 8 and SJW 4.
  TSEG1 24, TSEG2 9 and 2 Mbit/s are refused.
- 2000 frames in each direction at 500 kbit/s and 1 Mbit/s without loss:
  1300 to 1950 frames/s sent, 3970 and 7340 to 7450 frames/s received.
- Listen-only: no acknowledge, own frame dropped and never on the bus,
  reception of acknowledged frames, normal operation afterwards.
- Installer: an update from 0.1.22 with 0.1.21 still registered leaves only
  0.1.23 in `dkms status`, `/var/lib/dkms/cancasexl` and `/usr/src`. The
  installed module stays in place and other DKMS modules are unchanged. The
  hardware test passes again with the installed module.

Not covered: the position of the sample point was not measured, only
communication with each setting. Triple sampling is not offered. Other
transceiver piggybacks and other hardware revisions are untested.

Synthetic checks:
```sh
python3 tests/test_channel_start.py
python3 tests/test_dkms_cleanup.py
```
The first compiles the actual channel start and transmit entry with a command
stub using `cc`, the second runs the cleanup block of the installer with a
substituted `dkms`.

## Firmware loading in the module (0.2.0)

The device starts in boot code and keeps its firmware in RAM. Up to 0.1.23 a
udev rule started a service that loaded the firmware through usbfs and bound
the module afterwards. From 0.2.0 the module does this itself:

- After plugging in, the device is in USB configuration 1. The probe requests
  configuration 2 and runs again there.
- In configuration 2 the probe asks with command 0x33 whether boot code or
  firmware answers. Boot code: the module reads
  `/lib/firmware/cancasexl/cancasexl-8.7.16.bin` with `request_firmware()`,
  checks length and SHA-256, sends the image to the device, starts it and sets
  up the channels. Running firmware: the channels are set up directly.
- The query is repeated up to four times while no answer comes. A
  configuration request resets the USB data toggles of the host; the device
  keeps its own over the firmware start. After an odd number of packets to the
  boot code one transfer per direction is lost: the first query, then the
  answer to the second.
- No answer to four queries: one USB reset, then the same steps.
- Only the image of firmware 8.7.16 is accepted. A missing image, a different
  length or a different checksum ends the probe with a kernel message. Nothing
  is sent to the device, it stays in boot code.

`sudo bash kernel/install-autostart.sh` installs the image and the module, as
before from `kernel/firmware/` or from a `vcasexl.sys` given as argument. An
update from 0.1.23 or older removes the parts that are no longer needed: the
udev rule `80-cancasexl-kernel.rules`, `cancasexl-prepare@.service`,
`cancasexl-resume.service`, the system-sleep hook, loader and scripts in
`/opt/cancasexl-autostart` and the `blacklist cancasexl` entry.
`/etc/modprobe.d/cancasexl-autostart.conf` keeps the options only. The module
parameters `managed_handoff` and `bind_target` no longer exist.

### Changed behaviour

- The module is no longer blacklisted: it loads when the device is plugged in.
  `modprobe cancasexl` or `insmod` with a device attached is sufficient, with
  boot code and with running firmware.
- `rmmod` and `unbind` stop a running channel. Up to 0.1.23 the stop command
  did not reach the device: the kernel log showed `hardware stop failed`
  and the channel kept acknowledging on the bus until the device was unplugged.
- After a USB reset the device is back in boot code. The next probe loads the
  firmware again; the interfaces come back DOWN.
- A setting the firmware refuses with a complete answer no longer stops the
  device: `ip link set ... up` fails with `Invalid argument`, the channel stays
  DOWN, the other channel keeps running. USB and protocol errors still stop
  both channels until the device is replugged.
- System sleep: the module has no suspend callbacks. The kernel releases such a
  driver before suspend and probes again after resume, so the interfaces are
  DOWN afterwards as before.

### Diagnostics

```sh
sudo dmesg | grep -E 'cancasexl|firmware'
```

| Kernel message | Meaning |
|---|---|
| `firmware loaded from cancasexl/cancasexl-8.7.16.bin` | boot code found, image sent and started |
| `firmware ... not available (-2): run kernel/install-autostart.sh` | image missing in `/lib/firmware/cancasexl/` |
| `firmware ...: N bytes, expected 145738` | file is not the image |
| `firmware ... is not the image of firmware 8.7.16 (SHA-256)` | file is not the image |
| `no answer to the firmware query: USB reset` | device did not answer, reset and second attempt |
| `boot code reports one configuration (hardware version 2): not supported` | see below |

### Validation

Hardware as for 0.1.23: one CANcaseXL with firmware 8.7.16 and CANpiggy 251mag
on both channels, kernel 6.18 on arm64, two channels of a Vector VN1630A on
the same bus. Two runs with the build loaded by `insmod` and the image found
through the search path of the firmware loader, then one run with the
installed module.

Build loaded with `insmod`, 0.1.23 installed:

- Cold start after plugging in, twice: the module switches to configuration 2,
  loads the firmware and registers both interfaces 0.9 s after enumeration.
- Module removed and loaded with running firmware: no download.
- `unbind` and `rmmod` with a running channel: no node acknowledges on the bus
  afterwards, no `hardware stop failed`; `bind` and `insmod` bring the
  interfaces back without a download.
- USB reset with a running channel: the firmware runs again 0.3 s after the
  reset, the interfaces are back after 0.5 s and DOWN.
- Missing, altered (three bytes) and truncated image: refused with the
  messages above, the boot code keeps answering, the correct image works
  afterwards.
- Lost transfers after the firmware start: with one usbfs command to the boot
  code before `bind` the driver needs three queries and 1.4 s, with two
  commands one query and 0.4 s. Before the query was repeated the first case
  failed with `firmware does not answer after its start: -110`.
- Firmware started by another loader through usbfs: `bind` sets the channels
  up without a download.
- Each state was followed by traffic on both channels against the foreign
  controller. `tools/bittiming_listen_test.py`: 366 checks, 0 failed.
- `tools/device_test.py` (new): 87 checks, 85 passed. The two failures were in
  the script, which wrote twice to `bind` after a refused image; the kernel log
  shows every refusal. The script now writes once.

Update from 0.1.23 with `kernel/install-autostart.sh`, device unplugged:

- Removed: the udev rule, both service units, the system-sleep hook,
  `prepare.sh`, `resume.sh`, the loader and the image copy in
  `/opt/cancasexl-autostart`, the `blacklist` entry, source and build of
  0.1.23 in DKMS. No `cancasexl` unit is known to systemd afterwards.
- Installed: the image in `/lib/firmware/cancasexl/` (mode 0644, SHA-256 as in
  `kernel/firmware/README.md`), `cancasexl/0.2.0` as the only DKMS version of
  the module. Other DKMS modules unchanged. The module is not loaded after the
  installation.
- Cold start after plugging in: the system loads the module, the module loads
  the firmware, both interfaces are registered 0.9 s after enumeration. No
  service runs. Module parameters as set by the installer.
- `tools/device_test.py` with the installed module: 87 checks, 0 failed. The
  installed image is unchanged afterwards.
- `tools/bittiming_listen_test.py` with the installed module: 366 checks,
  0 failed.

Not covered: a boot of the host with the device attached,
`kernel/uninstall-autostart.sh`, and a refused firmware setting (synthetic
tests only).

Synthetic checks:
```sh
python3 tests/test_firmware_load.py
python3 tests/test_restart.py
```
The first compiles the actual loading functions and `command()` against a
simulated device: boot code and running firmware, repeated queries, lost
transfers after the start, USB reset, wrong images, boot code identities,
download packets and the order of the runtime setup.

### Not supported, not tested

- Hardware version 2 (serial numbers 01xxxx): the boot code reports one USB
  configuration. The module refuses the device with a kernel message.
- System sleep was not tested: the test host has no suspend support.
- Other firmware versions.
