# CANcase XL Linux driver

Experimental native SocketCAN driver for the Vector CANcase XL (USB 1248:1001).
Kernel module version: **0.1.23**. Firmware: **8.7.16**.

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
options or overrides of `isolate_can_errors=0`, `diagnose_channel=0`, and
`managed_handoff=1`. Equivalent boolean values such as 0/N and 1/Y are accepted.
It lists configuration source lines so additional files can be corrected manually.
External configuration files are never automatically deleted or rewritten.

After loading, the installer also checks the three actual sysfs parameter values
and unloads the module before enabling USB triggers. A mismatch stops installation
without printing success; inspect additional modprobe files, install rules and
kernel command-line options. Earlier installation steps may already have completed;
resolve the conflict and rerun the installer before reconnecting devices.

The driver remains version 0.1.19; this change affects installation only.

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
