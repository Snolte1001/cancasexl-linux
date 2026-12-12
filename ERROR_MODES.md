# CAN error policies (0.1.19)

The default `isolate_can_errors=0` now reports verified CAN errors and keeps the
controller running. `isolate_can_errors=1` restores the restrictive policy: stop
the affected channel on its first reported CAN error, then require down/up.
The parameter is read-only while loaded and applies to every attached CANcase.
Keep `diagnose_channel=0` for normal use.

## Pending transmission and recovery

After a verified TX-side CAN error, continuing mode retains the outstanding
frame and echo slot. The ordinary five-second receipt timeout is suppressed for
that frame. The controller may retransmit; the driver does not submit a duplicate
or report an unsuccessful attempt as a successful transmission. A later hardware
receipt releases the slot. Until then, further sends experience backpressure.
This can last indefinitely; administrative down/up aborts the pending send.
RX-side errors alone do not suppress the TX receipt watchdog.

A missing TX receipt without a TX-side CAN error stops only that channel after
five seconds (from 0.2.2: the channel is restarted, see below). Unknown
controller/error status also stops only the affected channel. Failure of a USB
stop command still escalates to a device-wide transport fault because the
command stream is then uncertain.

Active, Warning, Passive and Bus-off firmware states are identified. A matched
Windows CAN/USB short-circuit capture confirms Bus-off status 0x01 in tag 4.
The bus-off counter bytes are not valid live error counters: the driver invalidates
the counter cache and omits CAN_ERR_CNT instead of reporting the sentinel as 127.
Linux bus-off handling and restart have been exercised on physical hardware as described below.

## Select restrictive mode

Edit the existing managed option:

```sh
sudo sed -i 's/isolate_can_errors=0/isolate_can_errors=1/' /etc/modprobe.d/cancasexl-autostart.conf
```

Stop applications and unplug all CANcase devices, then unload the module:

```sh
sudo rmmod cancasexl
```

Reconnect the device and check:

```sh
cat /sys/module/cancasexl/version
cat /sys/module/cancasexl/parameters/isolate_can_errors
```

`Y` means restrictive; `N` means continuing. To restore continuing mode, replace
`isolate_can_errors=1` with `isolate_can_errors=0` and repeat unload/reconnect.
Reinstalling writes the installer default (continuing mode), but additional modprobe configuration files can override it. Inspect `modprobe --showconfig` and verify the loaded parameter after reconnecting. The installer checks effective modprobe options and verifies loaded parameter values.

## Hardware validation

Version 0.1.18 was exercised on physical hardware at 500 kbit/s with two
connected, terminated channels and no additional acknowledgement node.

- Continuing mode: ACK loss reached Error-Passive; restarting the peer succeeded
  under the error stream. The pending frame and subsequent traffic arrived.
- Both channel directions recovered to Error-Active without restarting the
  transmitting channel. No transport timeout or dropped frame was observed.
- Restrictive mode: the first reported CAN error stopped the affected channel
  and discarded its pending frame. Down/up restored successful communication.
- Reported error counters are cached from firmware events, not continuously
  sampled. Historical error statistics remain after recovery.

These checks validate ACK-loss recovery, not true bus-off or every CAN fault.
Bus-off encoding was subsequently identified from a matched CAN/USB capture.
The subsequent 0.1.19 bus-off checks are described below.
Keep all logs and captures outside the repository.

## Shared RX endpoint during channel transitions

Version 0.1.18 processes at most 16 RX transfers during drain while either channel remains active. It does not require the shared endpoint to become idle under continuous peer traffic/errors. Remaining events are parsed by the worker; transfers are not discarded. With both channels inactive, the strict idle check and 500 ms deadline remain in place. USB/parse failures still propagate.

The preceding 0.1.17 hardware test confirmed continued ACK retries and Error-Passive at TX counter 128, but restarting the peer failed because the shared RX drain never became idle. The 0.1.18 hardware checks above confirmed recovery in both channel directions.


## Bus-off and restart (0.1.19)

A confirmed Bus-off stops only the affected hardware channel, discards pending
transmissions and reports CAN_STATE_BUS_OFF / CAN_ERR_BUSOFF. CAN core increments
the bus-off count and controls the restart timer. Repeated or late records cannot
clear the latched state or re-arm the timer while that channel is inactive.

- `restart-ms 0` (default): no automatic restart. Remove the fault, then use
  `ip link set INTERFACE type can restart`, or explicitly cycle down/up.
- `restart-ms N`: CAN core requests restart after N milliseconds from the bus-off
  notification. This is a requested delay, not a hard real-time guarantee.
- Restart reuses the confirmed channel-start sequence under the USB I/O lock.
  A command/transport failure
  retains the existing device-wide fault handling and requires replug.
- Manual `type can restart` requires Bus-off and automatic restart disabled.
- Down and disconnect prevent pending restart work from reactivating a channel.
- Restrictive isolation may stop the channel on the first error before hardware
  reaches Bus-off. Use `isolate_can_errors=0`, `diagnose_channel=0` for these tests.
- A persistent physical fault may cause another Bus-off after restart. Pending
  frames from the previous Bus-off are not replayed by the driver.

Example configuration (bring the interface down first):

```sh
sudo ip link set can051969_1 down
sudo ip link set can051969_1 type can bitrate 500000 restart-ms 1000
sudo ip link set can051969_1 up
```

## Bus-off hardware validation scope

Version 0.1.19 was built and tested on Linux 7.0.0-38-generic with one CANcase XL
at 500 kbit/s, using a CAN H/CAN L short circuit.

- Both channels independently reported BUS-OFF and remained there after fault
  removal with restart-ms 0. The peer retained Error-Active without a restart.
- Manual restart succeeded on both channels, followed by bidirectional traffic.
- On channel 1, restart-ms 10000 triggered automatic recovery after approximately
  10.264 seconds; bidirectional traffic succeeded afterward.
- Administrative down during the pending delay cancelled restart and left the
  channel stopped; the restart counter did not increment.
- USB unplug during the pending delay followed by replug created fresh, stopped
  interfaces. No stale restart or kernel crash was observed in the supplied output.

This scope does not establish behavior for every bitrate, hardware revision,
persistent physical fault, or timing race. Keep logs and captures outside the repository.

## Refused settings (0.2.0)

A firmware command has three outcomes: accepted, refused by the firmware with
a complete answer, and USB or protocol error. Up to 0.1.23 a refusal counted
as a transport fault and stopped both channels until the device was replugged.
From 0.2.0 a refusal during channel start or restart stops only that channel
again and returns `Invalid argument`; the device stays usable. USB and
protocol errors keep the device-wide fault handling. The kernel log names the
refused command: `command op=0x.. field=. refused by the firmware`.

This path is covered by synthetic tests only (`tests/test_restart.py` and
`tests/test_firmware_load.py` on the `testing` branch). It was not provoked on
the device: the CAN core refuses settings outside the controller limits before
they reach the firmware.

## Open frames (0.2.1)

From 0.2.1 up to 32 frames per channel are with the device at once. What the
sections above say about the pending frame applies to all of them:

- After a transmit-side CAN error the open frames stay with the controller and
  the receipt deadline is suspended. The interface queue stays stopped once 32
  frames are open. A later receipt continues the queue.
- A missing receipt of the oldest open frame without a transmit-side CAN error
  stops that channel after five seconds. Each receipt starts the deadline
  again. From 0.2.2 the channel is restarted.
- Interface down, bus-off, restrictive isolation and the receipt timeout end
  all open frames. They count in `tx_dropped`. The channel stop empties the
  transmit queue of the device as well (see README.md): no frame from before
  the stop goes onto the bus after the next start or restart.

Bus-off was provoked on the hardware with a short circuit between CAN-H and
CAN-L while the channel sent at full rate, on both channels, with
`restart-ms 0`: the channel reported bus-off 3 ms after the first error and
stayed off; `ip link set ... type can restart` brought it back without a frame
from before (README.md, validation of 0.2.1). Automatic restart with
`restart-ms` above 0 and a channel taken down during a pending restart were
not part of that run.

## Overrun flag (observed with 0.2.1)

Bit 7 of the channel byte of an event record marks lost events. Up to 0.2.1
the driver counted it in `rx_over_errors` of the channel and treated it as a
device fault:

```
RX record failed: endpoint=0x82 actual=460 offset=316 tag=0x02 error=-75
transport/protocol fault -75; replug required (not classified as bus-off)
```

Seen once: both channels of one device on the same bus, sending at once at
500 and 125 kbit/s. The flag came in a CAN error record 17 ms after the second
channel had started; the last logged transmit error counter of the
500 kbit/s channel was 32. A reload of the module 18 s and 54 s later failed
(`probe with driver cancasexl failed with error -110`). A USB reset brought
the device back; the module loaded the firmware again.

The same state after a rejected receipt (counter-test without the flush
record, both channels running at the fault): a reload 13 s later failed with
-110. Four minutes later the firmware answered command 0x33 over usbfs. The
event endpoint delivered 30068 bytes in ten seconds and did not run empty:
the fault leaves both channels running. After a channel stop with the flush
record for both channels (`XL_STOP_EXTRA=0e tools/usb_probe ... stop`, a
tool on the `testing` branch) the module loaded without a USB reset and both
channels exchanged frames.

From 0.2.2 the flag is no device fault. The record that carries it is complete
and is handled like any other; the flag counts in `rx_over_errors` and
`rx_errors`, and sockets of a running channel get `CAN_ERR_CRTL` with
`CAN_ERR_CRTL_RX_OVERFLOW`. What the device dropped is unknown. A dropped
receipt shows at the next receipt, which does not fit the oldest open frame,
or at the receipt deadline; both restart the channel.

## Channel restart and device recovery (0.2.2)

Three levels, each with its own limit:

| Event | Reaction | Limit |
|---|---|---|
| receipt missing for five seconds without a transmit-side CAN error, or a receipt that does not fit the oldest open frame | channel restart: stop with queue flush, open frames dropped, start with the same settings, error frame `CAN_ERR_RESTARTED` (with `CAN_ERR_TX_TIMEOUT` after a missing receipt) | three restarts without a receipt in between, then stopped until down/up |
| USB error, protocol error, failed command, USB reset from outside | device recovery: interfaces detached, firmware checked, runtime set up again or image loaded again after a USB reset, channels that ran started, error frame `CAN_ERR_RESTARTED` | three attempts within 60 seconds, then faulted |
| attempts used up | faulted: `replug required` in the kernel log | `unbind` and `bind`, module reload or replug |

Unchanged: a refused setting stops only its channel (0.2.0), bus-off stops the
channel until the restart request (0.1.19), the restrictive policy stops the
channel at the first CAN error, and after a transmit-side CAN error the open
frames stay with the controller without a deadline.

What an application sees of a recovery:

- The carrier goes and comes back. The interface stays UP and keeps its
  index, sockets stay bound.
- Open frames count in `tx_dropped`, up to 32 per channel. The interface queue
  stands during the recovery. Measured with both channels sending at full
  rate: every frame the senders had handed over was confirmed or among the 32
  dropped ones. Received frames of that time are lost.
- One error frame `CAN_ERR_RESTARTED` per channel that ran, and the counter
  `restarts` of that interface rises by one.
- A channel that was DOWN stays DOWN. A channel that was bus-off stays bus-off;
  a restart request during the recovery fails and must be repeated.
- With the attempts used up the interfaces stay registered without carrier
  until the driver is bound again.

The times: 250 ms from the fault to the first attempt, one second between
attempts. Measured from the fault to running channels: 0.44 s without a USB
reset, 1.40 s with a USB reset by the driver, 2.36 s for a USB reset from
outside (README.md, validation of 0.2.2).

A channel whose frames cannot leave is restarted as well: with a second node
that sends at another bit rate and keeps the bus busy, the channel got no
receipt and reported no transmit error, and the receipt deadline restarted it
every five seconds. The fourth time it stays stopped until down/up.
