# CANcase XL Linux driver

Experimental native SocketCAN driver for the Vector CANcase XL (USB 1248:1001).
Kernel module version: **0.2.2**. Firmware: **8.7.16**.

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

After loading, the installer also checks the two actual sysfs parameter values.
A mismatch unloads the module again and stops installation
without printing success; inspect additional modprobe files, install rules and
kernel command-line options. Earlier installation steps may already have completed;
resolve the conflict and rerun the installer.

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
receipt records. Hardware validation of 0.1.21 confirmed DLC 8 and 15 in
reception and transmission on both channels at 500 kbit/s, compared with an
external analyser; with `cc-len8-dlc off`, DLC 15 is received as length 8.
DLC 0..15 with driver 0.2.2: "Raw DLC 9..15 on the device" below. No capture
files are stored in the repository.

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
The first compiles the actual channel start with a command stub using `cc`
(the transmit path: `tests/test_tx_window.py`), the second runs the cleanup block of the installer with a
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
  firmware again; the interfaces come back DOWN. From 0.2.2 the driver stays
  bound and a running channel runs again (see 0.2.2 below).
- A setting the firmware refuses with a complete answer no longer stops the
  device: `ip link set ... up` fails with `Invalid argument`, the channel stays
  DOWN, the other channel keeps running. USB and protocol errors still stop
  both channels until the device is replugged (up to 0.2.1; from 0.2.2 the
  driver recovers the device).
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

## Several frames in flight (0.2.1)

Up to 0.2.0 the worker thread sent one frame per channel and waited for its
receipt before the next one: 1300 to 1950 frames/s. From 0.2.1 the transmit
entry of the interface hands each frame to the device at once, and up to 32
frames per channel wait for their receipt.

- The device takes 34 transmit frames per channel and accepts no further
  transfer until a frame has left its queue (measured with
  `tools/usb_probe.c`). The window of 32 stays below that: a transmit URB
  never waits in the host controller.
- Bytes 2-3 of a transmit record come back in its receipt. The driver sends
  0x0100 plus the slot of the frame in its echo ring; the vendor driver sends
  0x0100 in every record.
- Receipts arrive in the order of transmission. A receipt must carry the tag,
  identifier, DLC and data of the oldest open frame. Anything else is a
  protocol fault as before, the kernel message is
  `TX receipt rejected: channel=. open=. expected_tag=. received_tag=. ...`.
  From 0.2.2 it restarts the channel instead.
- The interface queue stops at 32 open frames and continues with the next
  receipt.
- The worker thread receives, watches the receipt deadline and runs the
  commands. It polls without a pause while frames are open.
- The five-second receipt deadline belongs to the oldest open frame and starts
  again with each receipt. After a transmit-side CAN error the open frames
  stay with the controller, as before (see [ERROR_MODES.md](ERROR_MODES.md)).
- A transmit URB that fails stops the device like any other USB error:
  `USB TX failed: channel=. endpoint=0x0. status=.`. From 0.2.2 the recovery
  follows.

### Transmit queue flush

The channel stop (command 0x19) leaves the queued transmit frames in the
device. Of N frames without receipt, N-1 went onto the bus after the next
channel start (measured through usbfs with N = 10: 9 frames). With one frame in flight
this never showed.

A USB capture of the vendor driver gave the missing step: after the stop
command `xlDeactivateChannel` writes a 24-byte record with tag 0x0e and the
channel number to the transmit endpoint of the channel.
`xlCanFlushTransmitQueue` sends nothing over USB. The module writes the same
record in every channel stop: interface down, bus-off, a channel stopped after
an error, `rmmod` and `unbind`. Measured through usbfs with 1, 2, 3, 10, 33
and 34 open frames and with a full queue, on both channels: no frame on the
bus after the next start. Command 0x1e, which the vendor driver also sends in
its stop sequence, does not empty the queue on its own.

The device answers the record with a record of the same tag on the event
endpoint; the module passes over it.

### Changed behaviour

- Frames without receipt at a channel stop or at bus-off count in
  `tx_dropped`, up to 32 per stop. They are sent neither by the driver nor by
  the device after the next start.
- An application that keeps sending while its interface goes down sees a
  larger rise of `tx_dropped`: the frames it hands over during the stop count
  there as well. Measured at full rate: 132 to 230 per stop, see below.
- The module parameter `fast_poll` no longer exists. The kernel ignores an
  `options cancasexl fast_poll=...` line with the message
  `unknown parameter 'fast_poll' ignored`.

### Validation

Hardware as for 0.2.0. Runs with the build loaded by `insmod` while 0.2.0
stayed installed, then one run with the installed module.

Build loaded with `insmod`:

`tools/tx_window_test.py` (new), both channels of the device on one bus, the
foreign controller DOWN: 292 checks, 0 failed. The sections `noack` and `stop`
ran once more with the final check for frames from before a restart: 224
checks, 0 failed.

- Throughput, one channel sending and the other one receiving, 5 s per
  direction: 3606 and 3619 frames/s at 500 kbit/s, 5996 and 6000 frames/s at
  1 Mbit/s, every frame confirmed and received. The run before gave 3638 and
  3649, 6040 and 6056. Up to 0.2.0: 1310 and 1950 frames/s.
- 20000 numbered frames per direction at 500 kbit/s and at 1 Mbit/s: received
  and confirmed in order, nothing dropped. With both channels sending at once:
  the same, 4318 and 7461 frames/s on the bus.
- 1, 2, 10, 32 and 40 frames without an acknowledging node, then interface
  down and up, on both channels: `tx_dropped` rises by the number of open
  frames (32 for 40 frames). After the restart the other channel receives
  nothing for one second; then 200 frames per direction arrive in order and
  each one is confirmed.
- Interface down while it sends at full rate, six rounds: the frames up to the
  stop arrive in order, none after the restart. Every frame the sender handed
  over is in `tx_packets`, in `tx_dropped` (132 to 230 per stop) or among the
  at most 10 frames of the interface queue. 1 to 6 frames per round were on
  the bus without a receipt taken by the driver. Afterwards the receiving
  channel reported a receive error counter of 1 in most rounds, state
  error-active.
- Bus-off with open frames (`--only short`): CAN-H shorted to CAN-L by hand
  while one channel sends at full rate, once per channel. Bus-off 3 ms after
  the first error, with 18 and 19 error frames; the receiving channel stays on
  the bus, error-passive. All 68748 and 34264 frames before the fault were
  confirmed and received in order; the open frames count in `tx_dropped`.
  Without a restart request the channel stays bus-off and sends nothing. After
  `ip link set ... type can restart`: no frame from before, 200 frames per
  direction in order, both channels error-active. The receiving channel
  reports its way back (warning at a receive error counter of 127, active at
  95). The round of the second channel was repeated: at the first attempt the
  short was still on the bus at the restart, and both channels went bus-off
  with the first frame.
- Counter-test with a build that leaves out the flush record in the channel
  stop: one open frame passes. With two, the frame left in the device goes
  onto the bus ahead of the first frame sent after the restart, not in the
  second before it. The driver rejects its receipt
  (`TX receipt rejected: channel=1 open=32 expected_tag=0x0100
  received_tag=0x0101 ...`) and stops the device.

Further runs with the same build:

- `tools/bittiming_listen_test.py`: 366 checks, 0 failed. Its load section
  against the foreign controller: 3528 and 3587 frames/s sent at 500 kbit/s,
  6010 and 6042 at 1 Mbit/s.
- `tools/device_test.py` with the sections reload, unbind, rmmod and reset:
  67 checks, 0 failed.
- `tools/timestamp_test.py` in both directions: passed.
- `tools/rtr_loadtest.py`, 30 s each with 1000 frames/s and window 4 and with
  3000 frames/s and window 8: passed, 22566 and 49356 frames per channel.
- The kernel log of that run contains no fault, no rejected receipt and no
  failed transfer.

Update from 0.2.0 with `kernel/install-autostart.sh`, device unplugged:

- `cancasexl/0.2.1` is the only DKMS version of the module; source and build
  of 0.2.0 are removed, other DKMS modules and the firmware image are
  unchanged. The installed module has the `srcversion` of the build of the
  runs above.
- Cold start after plugging in: the system loads the module, the module loads
  the firmware, both interfaces are registered 0.9 s after enumeration.
- `tools/tx_window_test.py` with the bus check in front: 293 checks, 0 failed.
  3651 and 3635 frames/s at 500 kbit/s, 6060 and 6043 at 1 Mbit/s; both
  channels at once 4318 and 7622 frames/s on the bus; `tx_dropped` 149 to 218
  per stop under load.
- `tools/timestamp_test.py` in both directions and `tools/rtr_loadtest.py`
  with both settings: passed, 21879 and 49574 frames per channel.
- `tools/bittiming_listen_test.py`: 366 checks, 0 failed. Its load section:
  3545 and 3597 frames/s sent at 500 kbit/s, 6117 and 6064 at 1 Mbit/s.
- `tools/device_test.py`: 87 checks, 0 failed. The installed image is
  unchanged afterwards.
- The kernel log of the runs before `tools/device_test.py` contains no fault,
  no rejected receipt and no failed transfer.
- The two runs against the foreign controller were started a second time: at
  the first attempt its channels were not connected to the bus, and no frame
  was acknowledged.

Not covered: automatic restart after bus-off (`restart-ms` above 0), system
sleep, other firmware versions. An attempt to reach bus-off without a short
circuit, both channels sending at once at 500 and 125 kbit/s
(`--only busoff`), ended after 17 ms with an event record that carries the
overrun flag, which the driver treats as a device fault (see
[ERROR_MODES.md](ERROR_MODES.md)).

Synthetic checks:
```sh
python3 tests/test_tx_window.py
python3 tests/test_worker_stop.py
```
The first compiles the transmit entry, the receipt check, the channel stop,
bus-off, the halt of a channel and the cancelling of open frames against a
simulated USB core and echo ring: full window, slot tags, receipts in order,
rejected receipts, failed and refused URBs, the flush record in the stop
sequence, open frames at bus-off. The second compiles the worker thread: a
failed transmit URB, the receipt deadline, polling while frames are open.

## Restart and recovery without replugging (0.2.2)

Up to 0.2.1 a missing receipt stopped the channel until down/up, and every USB
or protocol error stopped both channels until the device was replugged. From
0.2.2 the driver brings the channel or the device back by itself. Interfaces,
sockets and settings stay; frames and events of the time in between are lost.

### Channel restart

- The receipt of the oldest open frame is missing for five seconds, or a
  receipt does not fit the oldest open frame: the channel is stopped with the
  queue flush and started again with its settings. The open frames count in
  `tx_dropped`. Sockets get an error frame with `CAN_ERR_RESTARTED`, after a
  missing receipt together with `CAN_ERR_TX_TIMEOUT`, and the counter
  `restarts` of the interface rises (`ip -details -statistics link show`).
- Three restarts without a receipt in between are the limit. When a fourth one
  is due the channel stays stopped until down/up, as it did up to 0.2.1 at the
  first missing receipt. A receipt, interface up and a bus-off restart begin
  the count again.
- After a transmit-side CAN error the receipt deadline stays suspended as
  before: a frame nobody acknowledges restarts nothing.
- The overrun flag of an event record (bit 7 of the channel byte) no longer
  faults the device. It counts in `rx_over_errors` and `rx_errors`; sockets of
  a running channel get `CAN_ERR_CRTL` with `CAN_ERR_CRTL_RX_OVERFLOW`. A
  receipt lost that way ends in the channel restart above.

### Device recovery

A USB error, a protocol error and a USB reset from outside fault the device.
Both interfaces are detached: no carrier, the interface queue stands. The
worker thread then brings the device back:

1. 250 ms after the fault it reads away answers to earlier commands and asks
   the firmware with command 0x33.
2. The firmware answers: both channels are stopped, their transmit queues
   emptied, the event endpoint is read until it stays empty and the runtime is
   set up again.
3. No answer, or step 2 failed: USB reset, then the image is loaded and
   started as in the probe. After a USB reset from outside the boot code
   answers already and the image is loaded without a further reset.
4. The channels that ran are started with their settings and both interfaces
   are attached. Sockets of a started channel get `CAN_ERR_RESTARTED`, its
   counter `restarts` rises.

A failed attempt is repeated after one second. Three attempts within 60
seconds are allowed, successful ones included. The next fault within that time
leaves the device faulted: `3 recovery attempts within 60 s are used up;
replug required`. From there `unbind` and `bind`, a reload of the module or
replugging bring the device back.

The driver has the callbacks `pre_reset` and `post_reset`: the USB core no
longer unbinds it for a USB reset. The interfaces stay registered with their
index and a channel that ran runs again once the firmware is loaded.

An unplugged device is not recovered. Its transfers fail before the hub
reports the unplugging, so the kernel log has the fault line with
`recovery follows` first; the disconnect ends the recovery and removes the
interfaces.

The probe uses step 2 as well when it finds the firmware running. Up to 0.2.1
a module reload after a fault with running channels ended with
`probe ... failed with error -110`: nobody had read the event endpoint and the
channel report of command 4 did not arrive (see
[ERROR_MODES.md](ERROR_MODES.md)).

### Changed behaviour

- A fault no longer ends in `replug required` at once. An application sees the
  carrier go and come back, loses the open frames and the received frames of
  the time in between and gets `CAN_ERR_RESTARTED` on the channels that ran.
  The interface queue stands while the interface is detached.
- After a USB reset a running channel is UP and runs again. Up to 0.2.1 the
  interfaces were registered anew and DOWN.
- The counter `restarts` counts bus-off restarts, channel restarts and
  recoveries.
- A channel that is bus-off keeps that state through a recovery. A restart
  request that arrives while the device is faulted fails; it must be repeated
  after the recovery.
- A missing firmware image shows at the recovery as well: three failed
  attempts, then the faulted state. `unbind` and `bind` with the image in
  place bring the device back.
- `rmmod` and `unbind` of a faulted device do not stop its channels, as
  before. The next probe stops them.

### Kernel messages

| Kernel message | Meaning |
|---|---|
| `channel N restarted: TX receipt timeout (restart K of 3 without a receipt)` | receipt missing for five seconds, channel restarted |
| `TX receipt rejected: channel=N ...` and `channel N restarted: TX receipt rejected (...)` | a receipt did not fit the oldest open frame, channel restarted |
| `channel N stopped: TX receipt timeout; down/up required` | fourth restart due without a receipt in between |
| `channel N: overrun flag, the device lost events` | the device dropped events, rate limited |
| `transport/protocol fault E (not classified as bus-off); recovery follows` | device fault, E is the error code |
| `USB reset from outside` | reset through usbfs or the USB core, the firmware is gone |
| `recovery attempt K of 3` | attempt begins |
| `recovery without a USB reset failed: E` | step 2 failed, USB reset follows |
| `recovery: USB reset` | reset by the driver |
| `channel N started again` | channel ran before the fault and runs again |
| `device recovered` | attempt succeeded |
| `recovery attempt K failed: E` | next attempt one second later |
| `3 recovery attempts within 60 s are used up; replug required` | faulted until unbind/bind, module reload or replug |
| `no report of channel N within 2 s after command 4` | channel report missing during the runtime setup |
| `the event endpoint did not run empty within 2 s` | events kept coming after both channels were stopped |

### Fault injection for tests

`make XL_TEST=1` in `kernel/` builds a module with the writable parameter
`test_fault`; `modinfo` shows `test_build: fault injection` for it. The DKMS
build and a plain `make` do not contain it. `tools/recovery_test.py` writes
the codes:

| Code | Effect |
|---|---|
| 11, 12 | the next receipt of channel 1 or 2 is dropped |
| 21, 22 | every receipt of channel 1 or 2 is dropped until another value is written |
| 50 | device fault |
| 51 | device fault, and the recovery without a USB reset fails |
| 52 | device fault, and every recovery attempt fails |
| 60 | the recovery attempts made so far are forgotten |

### Validation

Hardware as for 0.2.1. One run with builds loaded by `insmod` while 0.2.1
stayed installed: the build with fault injection for
`tools/recovery_test.py` and `tools/device_test.py`, the build without it for
the rest. Then the update and one run with the installed module.

Builds loaded with `insmod`:

`tools/recovery_test.py` (new), both channels of the device on one bus, build
with fault injection: 243 checks, 0 failed.

- One receipt dropped after a single frame, on both channels: restart 5.0 s
  later with `CAN_ERR_RESTARTED` and `CAN_ERR_TX_TIMEOUT`. The frame was on
  the bus, is not confirmed and counts in `tx_dropped`. The same sockets
  transfer 200 frames per direction afterwards.
- One receipt dropped in a stream at full rate: the next receipt is rejected
  and the channel restarts 20 ms after the injection. The sender goes on with
  the same socket at 3604 and 3619 frames/s. Of 5525 and 5552 sent frames 32
  each count in `tx_dropped` and all others are confirmed; 4 of the 32 had
  been on the bus.
- Every receipt dropped: restarts after 5, 10 and 15 s, each with its error
  frame; after 20.1 s the channel stops with `down/up required` and the other
  channel stays error-active. Four full windows, 128 frames, reached the other
  channel in order and none was confirmed. Down and up bring the channel back.
- Device fault while both channels send to each other at full rate: recovered
  0.44 s after the fault without a USB reset (the attempt itself 0.18 s). With
  that way failing: USB reset by the driver, image loaded, recovered after
  1.40 s. USB reset through usbfs: recovered 2.36 s after the reset began. In
  all three cases both interfaces keep index and state UP, each socket gets
  one error frame `CAN_ERR_RESTARTED`, `restarts` rises by one per channel and
  both senders go on with the same sockets at the rate from before, 2150
  frames/s per direction. Per channel the 32 open frames count in
  `tx_dropped`; every other frame the senders had handed over is confirmed.
  Confirmed and received frames have one gap each.
- Three faults within a minute are recovered as attempts 1 to 3; the fourth
  leaves the device faulted. With every attempt failing the device is faulted
  3.9 s after the fault. In both cases the interfaces stay registered, and
  `unbind` followed by `bind` brings the device back without a USB reset and
  without a download: 200 frames per direction, both controllers error-active.

`tools/device_test.py` with the sections reload, unbind, rmmod, reset and
image, build with fault injection: 112 checks, 0 failed.

- USB reset with one channel UP: the driver stays bound and the channel runs
  again 2.3 s after the reset began. Both interfaces keep their index, the
  other channel stays DOWN, the channel acknowledges frames of the foreign
  controller again and counts one restart.
- Altered, truncated and missing image at the `bind` of a device in boot code:
  refused as before.
- USB reset of the bound device without an image: three failed attempts one
  second apart, then the faulted state with both interfaces registered.
  `unbind` and `bind` with the image in place load the firmware; both channels
  exchange frames with the foreign controller.

Build without fault injection:

- `tools/recovery_test.py --only usbreset`: 31 checks, 0 failed, recovered
  2.34 s after the reset began.
- `tools/tx_window_test.py`: 292 checks, 0 failed. 3610 and 3618 frames/s at
  500 kbit/s, 5998 and 6000 frames/s at 1 Mbit/s; both channels at once 4318
  and 7457 frames/s on the bus; `tx_dropped` 146 to 192 per stop under load.
- `tools/tx_window_test.py --only busoff`, both channels sending at once at
  500 and 125 kbit/s, two rounds. Round 1, channel 2 at 125 kbit/s: one event
  record with the overrun flag 22 ms after the second channel had started,
  counted in `rx_over_errors` of channel 2, no device fault. No bus-off within
  15 s: the 500 kbit/s channel stayed error-passive without an acknowledge,
  the 125 kbit/s channel got no receipt and was restarted at its receipt
  deadline three times. Round 2, channel 1 at 125 kbit/s: that channel was
  bus-off 13 ms after the second channel had started; restart on request, 200
  frames per direction afterwards, both controllers error-active. One check of
  the script failed in round 2: it allowed 32 dropped frames and found 77, the
  open frames and those the sender had handed over after bus-off. The check
  now counts as the stop section does. A bus check after the experiment
  passed.
- Before the first module load of the run both channels got a channel stop
  with the flush record through usbfs although neither ran: the firmware
  answered afterwards and the module registered both interfaces.
- The kernel log of the run contains no warning, no oops and no blocked task.

Update from 0.2.1 with `kernel/install-autostart.sh`, device unplugged, then
one run with the installed module:

- `cancasexl/0.2.2` is the only DKMS version of the module; source and build
  of 0.2.1 are removed, other DKMS modules unchanged. The installed module has
  the `srcversion` of the build tested before, no `test_build` entry and no
  parameter `test_fault`.
- Cold start after plugging in: the system loads the module, the module loads
  the firmware, both interfaces are registered 0.9 s after enumeration.
- Unplugged while both channels sent to each other at full rate
  (`tools/recovery_test.py --only unplug`, new section): the first failed
  transfer faults the device, the kernel reports the disconnect 83 ms later,
  no recovery attempt begins, both senders end and the interfaces are removed.
  Plugged in again: cold start as above, 200 frames per direction. 17 checks,
  0 failed.
- Bus-off by a short circuit between CAN-H and CAN-L while the channel sent at
  full rate (`tools/tx_window_test.py --only short`), one round per channel:
  bus-off reported, the other channel error-passive, the channel stays
  bus-off without a restart request, no frame from before on the bus after
  the restart, 200 frames per direction. 35 checks, 0 failed.
- `tools/tx_window_test.py`: 293 checks, 0 failed. 3647 and 3649 frames/s at
  500 kbit/s, 6042 and 6052 frames/s at 1 Mbit/s; both channels at once 4318
  and 7619 frames/s on the bus; `tx_dropped` 141 to 172 per stop under load.
- `tools/timestamp_test.py` in both directions and `tools/rtr_loadtest.py` at
  1000 and 3000 frames/s: passed.
- `tools/bittiming_listen_test.py`: 366 checks, 0 failed.
- The kernel log of these four tools contains no restart, no recovery and no
  fault.
- `tools/recovery_test.py --only usbreset`: 32 checks, 0 failed, recovered
  2.34 s after the reset began.
- `tools/device_test.py`: 112 checks, 0 failed. The installed image is
  unchanged afterwards.
- `tools/tx_window_test.py --only busoff`: as before. One record with the
  overrun flag 18 ms after the second channel had started, counted on
  channel 2, no device fault. Round 1 without bus-off and with three restarts
  of the 125 kbit/s channel at its receipt deadline; round 2 with bus-off of
  the 125 kbit/s channel after 13 ms, restart on request, 200 frames per
  direction. One check of the script failed in round 2 again: of 93 frames
  the sender had handed over, 82 count in `tx_dropped` and 11 were in the
  interface queue, whose `tx_queue_len` is 10. The queue holds one frame
  more: a frame the queue discipline had taken out when the driver stopped
  the queue goes back to it outside that limit (`dev_requeue_skb()` in
  `net/sched/sch_generic.c`). The check allows 11 now. A bus check after the
  experiment passed.
- The kernel log of the run contains no warning, no oops and no blocked task.
- A later run of the sections `stop` and `busoff` with that check, installed
  module. `tools/tx_window_test.py --only stop`: 84 checks, 0 failed, 9 to 10
  frames in the interface queue per stop. `--only busoff`: 13 checks,
  0 failed. Round 1 without bus-off and with three restarts as before, the
  overrun flag once on channel 2, no device fault. Round 2 with bus-off of
  the 125 kbit/s channel: of 92 frames the sender had handed over, 81 count
  in `tx_dropped` and 11 were in the interface queue; restart on request, 200
  frames per direction. The bus checks before and after passed; the kernel
  log of this run contains no device fault, no recovery and no warning.

Not covered: unplugging during a recovery attempt, a recovery with one channel
bus-off, a restart request during a recovery, a USB error that is neither a
reset nor an unplugging (the other faults were injected), a setting refused
while a channel is started again, automatic restart after bus-off
(`restart-ms` above 0), a boot of the host with the device attached, system
sleep, other firmware versions.

Synthetic checks:
```sh
python3 tests/test_recovery.py
python3 tests/test_worker_stop.py
python3 tests/test_tx_window.py
python3 tests/test_firmware_load.py
```
The first is new. It compiles the fault handler, the channel restart, the
overrun handler, the recovery and the reset callbacks against a simulated
device and records the order of their steps: restart with its limit, refused
and failed restart, recovery with and without USB reset, failing attempts,
the limit of three attempts and its window, an unplugged device, a reset from
outside before and during a recovery; and the channel stop with the reading
of the event endpoint before the runtime setup. The others were extended: the
worker waits for the time of an attempt and for the end of a reset from
outside, a receipt that does not fit marks the channel instead of faulting
the device, and the runtime setup differs between probe and recovery.

## Installation with the device connected (installer, driver 0.2.2)

Up to here the installer refused to run while a CANcase XL was connected. The
condition came from the versions up to 0.1.23: a udev rule started a service
at plug-in, the service loaded the firmware through usbfs and handed the
device to the module. The installer replaced these parts, and only a plug-in
started them again. From 0.2.0 the module loads the firmware itself and gives
a device up when it is unloaded. The driver is unchanged and stays at 0.2.2;
this change affects `kernel/install-autostart.sh` and
`kernel/install-dkms.sh` only.

### Changed behaviour

- A connected CANcase XL may stay connected during installation and update.
  The installer unloads the module, which stops running channels and removes
  the interfaces, and loads the installed module at the end. It waits up to
  15 seconds for the interfaces of every connected CANcase XL and says whether
  the module has taken the device over.
- The interfaces are new afterwards and DOWN, as after plugging in: a socket
  bound to an old interface gets an error, bit rate and state are set again.
  The firmware keeps running in the device; the module loads the image only
  when it finds the boot code.
- The module stays loaded after the installation, with or without a device.
  Before, the installer unloaded it again.
- An update from 0.1.23 or older needs the device unplugged as before. The
  installer recognises such an installation by its parts (udev rule, service
  units, system-sleep hook, loader and scripts in `/opt/cancasexl-autostart`)
  or by a loaded module older than 0.2.0. With a device connected it stops
  before it changes anything; with the device unplugged it updates as before.
- A connected device that has no interfaces after the wait is reported; the
  installation is complete then. A device of hardware version 2 is such a
  device.
- After loading, the installer compares the `srcversion` of the loaded module
  with the installed one and stops when they differ.
- An installer that stops with an error after it has unloaded the module
  leaves a connected device without interfaces. They come back with the next
  successful run or with `sudo modprobe cancasexl`.

### Validation

Hardware and host as for 0.2.2, DKMS 3.2.2, driver 0.2.2 installed and loaded,
the device connected the whole time. The installer ran twice from the source
tree. Both runs installed 0.2.2 again with unchanged module sources: DKMS
skipped the build and replaced the installed module file.

- Both channels UP at 500 kbit/s, each sending about 900 frames/s to the
  other: the installer ended after 20 s without error and reported the device
  as taken over. Both senders ended with `No such device or address`. The
  interfaces were missing for 18 s and came back with new interface indexes,
  DOWN. The module did not load the firmware again.
- Module unloaded and the device reset over usbfs, which leaves it in boot
  code without a driver: the installer ended after 19 s, the module loaded
  the firmware once and registered the interfaces 0.2 s later.
- After each run: a bus check between both channels passed, the loaded and
  the installed module have the `srcversion` of the build tested for 0.2.2,
  `cancasexl/0.2.2` is the only DKMS version, image, modprobe options and the
  other DKMS modules are unchanged. `cancasexl-info` lists both channels. The
  kernel log of the run contains no fault and no warning. 62 checks,
  0 failed.

One observation outside the run: the host had been started with the device
connected 22 minutes before. A service of the host had found the USB port of
the device silent and had switched it off for 3 s; the device enumerated
10.7 s after the kernel start, the module loaded the firmware and registered
the interfaces 0.9 s later. The first bus check of the run used these
interfaces. This is one start of one host, not a test.

Not covered: an update from 0.1.23 or older with the device connected (the
refusal is checked synthetically only), an update to another module version
with the device connected, a device of hardware version 2, more than one
CANcase XL, other DKMS versions.

Synthetic check:
```sh
python3 tests/test_install_devices.py
```
It runs the device check and the interface check of the installer against a
directory tree in place of `/sys`, `/etc` and `/opt`: no device, a connected
device with and without an installation, each part of an installation up to
0.1.23 alone, a dangling link, a loaded module of an old and of a current
version, other USB devices, interfaces that come during the wait and a device
that stays without interfaces.

## Raw DLC 9..15 on the device (test tool, driver 0.2.2)

The handling of Classical CAN frames with a raw DLC of 9..15 dates from
0.1.21. Its device validation covered DLC 8 and 15 with the transmit path of
that version: one frame on its way per channel. Since 0.2.1 up to 32 frames
are on their way, and no device run had sent or received a DLC above 8 with
that path. `tools/dlc_test.py` (new) does. The driver is unchanged and stays
at 0.2.2.

### Validation

One CANcaseXL (firmware 8.7.16) on kernel 6.18 on arm64, installed module
0.2.2, both channels on one terminated bus at 500 kbit/s. Two channels of a
VN1630A on the same bus observed in listen-only mode.

- Each channel sent 64 frames to the other one: standard and extended
  identifiers, data and remote frames, DLC 0..15. This ran four times, with
  `cc-len8-dlc` on and off on either channel: eight exchanges.
- Sender and receiver with `cc-len8-dlc on`: the receiver delivers DLC 9..15
  in `len8_dlc` with length 8 and eight data bytes, a remote frame the same
  without data.
- Receiver with `cc-len8-dlc off`, the default: DLC 9..15 arrives as length 8
  with `len8_dlc` 0.
- Sender with `cc-len8-dlc off`: a frame handed over with `len8_dlc` 9..15
  goes onto the bus with DLC 8.
- Every frame came back to its sender as its confirmation, and both
  observers received every frame with its length and its data.
- Load with `cc-len8-dlc on`: both channels sent 3200 frames at once, DLC
  0..15 in turn. All receipts and all frames arrived in order with their raw
  DLC; both observers have both sequences complete and in order.
- 2912 frames with a DLC above 8 were on the bus.
- After every exchange: no error frame, both channels error-active with
  error counters 0. The packet and byte counters of sender and receiver
  match exactly (184 bytes in 64 frames, 18400 in 3200); `tx_dropped`,
  `rx_dropped`, `tx_errors` and `rx_errors` did not change.
- 124 checks, 0 failed. The kernel log of the run contains only the messages
  of the driver for opening a channel: no rejected record, no device fault,
  no channel restart, no recovery. `rx_over_errors` stayed 0. The bus check of
  `tools/tx_window_test.py` passed before and after.

Not covered: a sender other than the CANcase XL. The raw DLC on the bus is
shown by the second channel of the same device; the driver of the observers
has no `cc-len8-dlc` and reports length 8. Bit rates other than 500 kbit/s.
A record with a DLC byte above 15: the device cannot be made to send one,
the rejection is checked synthetically only (`tests/test_classic_dlc.py`).

Synthetic check, added after the run:
```sh
python3 tests/test_tx_window.py
```
Up to the run it sent DLC 0..8 only. It now hands frames with `len8_dlc`
9..15 to `xl_xmit()`, data and remote frames, with and without
`cc-len8-dlc`: the transmit record carries the raw DLC with the mode and 8
without it, and eight data bytes. The receipt must carry the same DLC and
the same eight bytes; the other DLC of length 8 and a changed eighth byte are
rejected. A `len8_dlc` outside 9..15 or beside a length below 8 does not
count. Six altered drivers fail the test and passed it before: the transmit
record with the length, `len8_dlc` taken without the mode, the remembered
frame without `len8_dlc`, the receipt compared with the length, no data
comparison above DLC 8, the eighth data byte not compared.
