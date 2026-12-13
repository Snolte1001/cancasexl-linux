# Hardware tests

Install the driver using README.md first. These scripts are optional and do not run in the driver data path.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

## Two separate buses

Connect Vector channel 1 to external SocketCAN peer `can0` at 500 kbit/s.
Connect Vector channel 2 to peer `can1` at 1 Mbit/s. Terminate both buses correctly.
Verify peer names; they can change between boots. Replace serial 123456 with your device serial number.

```sh
sudo ip link set can0 down
sudo ip link set can0 type can bitrate 500000 listen-only off restart-ms 0
sudo ip link set can0 up
sudo ip link set can1 down
sudo ip link set can1 type can bitrate 1000000 listen-only off restart-ms 0
sudo ip link set can1 up
sudo .venv/bin/python -m cancasexl.kernel_test \
  --interfaces can123456_1 can123456_2 --peers can0 can1 \
  --traffic stream --window 4 --rate 1000 --seconds 30 \
  --report "$HOME/kernel_test.json"
```

## Mixed RTR and data traffic

For this separate test, connect the two Vector channels to each other on one terminated bus.
Configure both channels to 1 Mbit/s and bring them UP before starting:

```sh
python3 tools/rtr_loadtest.py --interfaces can123456_1 can123456_2 \
  --rate 1000 --seconds 30 --window 4 --report "$HOME/rtr_test.json"
```

The script checks standard/extended identifiers, data/RTR flags, DLC and data payloads.
The requested rate is a target; consult achieved rates in the generated report.

## Bit timing and listen-only

Connect both Vector channels and two channels of a different CAN adapter (`can0`, `can1`) to one
terminated bus with nothing else on it. The script sets all four interfaces itself, sends at
5 kbit/s to 1 Mbit/s, also without an acknowledging node, and leaves the interfaces DOWN:

```sh
sudo python3 tools/bittiming_listen_test.py --dut can123456_1 can123456_2 --peer can0 can1
```

`--only rates,timings,load,listen` selects sections, `--count` the frames per direction of the load section.

## Firmware loading and driver life cycle

Same bus as above; one channel of the other adapter is sufficient. Unplug other CANcase XL devices.
The script removes and loads the module, unbinds and binds the driver, resets the device on USB and
offers an altered, a truncated and no firmware image. For the missing image it renames the installed
image and renames it back. From 0.2.2 the driver stays bound during a USB reset: `reset` expects the
running channel to run again, `image` unbinds the driver before it resets the device and also checks
that a reset of the bound device without an image ends in the faulted state, from which `unbind` and
`bind` with the image bring the device back. With `--replug` it also asks to unplug and replug the
device:

```sh
sudo python3 tools/device_test.py --dut can123456_1 can123456_2 --peer can0 --replug
```

`--module kernel/cancasexl.ko --image kernel/firmware/cancasexl-8.7.16.bin` tests a build that is
not installed: the module is loaded with `insmod`, the image is offered through the search path of
the firmware loader (`/sys/module/firmware_class/parameters/path`), which the script restores.
`--only reload,unbind,rmmod,reset,image,replug` selects sections.

`tools/usb_probe.c` is the usbfs tool the measurements for 0.2.0 and 0.2.1 were taken with (firmware
state, USB reset, pipelined transmission, boot code download, channel stop with queued frames).
Release the driver from the device before using it; `cc -O2 -o usb_probe tools/usb_probe.c` builds
it, without arguments it prints its commands. `XL_STOP_EXTRA=0e` adds the queue flush record to the
channel stop of its transmit test and of `stop`, `XL_STOP_EXTRA=1e` command 0x1e to the transmit
test. `drain` reads the event endpoint until it stays empty, ten seconds at most.

## Transmit window and queue flush

Connect the two Vector channels to each other on one terminated bus. No other node may acknowledge
on it: disconnect other adapters or keep their interfaces DOWN. The script sets both interfaces
itself and leaves them DOWN:

```sh
sudo python3 tools/tx_window_test.py --dut can123456_1 can123456_2
```

| Section | Content |
|---|---|
| `throughput` | one channel sends as fast as the driver takes frames, 5 s per direction at 500 kbit/s and 1 Mbit/s; required: 3300 and 5500 frames/s (`--min-500k`, `--min-1m`) |
| `order` | 20000 numbered frames per direction (`--count`), received and confirmed in order |
| `both` | the same with both channels sending at once |
| `noack` | 1, 2, 10, 32 and 40 frames without an acknowledging node, interface down and up: no frame of them on the bus afterwards |
| `stop` | interface down while it sends at full rate, six rounds: frames up to the stop in order, none afterwards; every sent frame is in `tx_packets`, in `tx_dropped` or in the interface queue (`tx_queue_len` frames and one more) |

`--only` selects sections; without it the five above run. Three more sections exist:

| Section | Content |
|---|---|
| `check` | 20 frames in each direction; when it fails, the other sections of the call are left out |
| `short` | bus-off with open frames, needs a person at the bus: one channel sends at full rate, the script asks for a short circuit between CAN-H and CAN-L and waits for bus-off (`--short-wait`, 120 s), then asks to remove it and to press Enter. The channel must stay bus-off; after `ip link set ... type can restart` no frame from before may be on the bus. One round per channel, `--short-victim` selects one |
| `busoff` | experiment: both channels send at once at 500 and 125 kbit/s until one is bus-off. With firmware 8.7.16 the device sets the overrun flag on that way (ERROR_MODES.md), up to 0.2.1 a device fault |

After a restart the script first listens for one second and then sends 200 frames per direction. A
frame left in the device shows in the second step: it goes onto the bus ahead of the first new
frame, and the driver rejects its receipt.

## Raw DLC 9..15

Connect the two Vector channels to each other on one terminated bus. Channels of another adapter on
the same bus may observe: the script sets them to listen-only, so they acknowledge nothing. It sets
all interfaces itself, sends at 500 kbit/s, leaves the interfaces DOWN and sets `cc-len8-dlc` and
`listen-only` back to what it found:

```sh
sudo python3 tools/dlc_test.py --dut can123456_1 can123456_2 --observer can0 can1
```

| Part | Content |
|---|---|
| bus check | nine frames with DLC 0..8 per direction; when it fails, the other parts are left out. An observer that sees none of these frames is left out |
| `cc-len8-dlc` | four rounds: the switch on and off on either channel. In each round both channels send 64 frames to the other one: standard and extended identifiers, data and remote frames, DLC 0..15. Per frame: the confirmation of the sender, length, `len8_dlc` and data at the receiver, length and data at every observer. Per direction: no error frame, packet and byte counters; per round: both channels error-active with error counters 0 |
| load | both channels send 3200 frames at once (`--count`), DLC 0..15 in turn, `cc-len8-dlc on`: receipts and frames in order, at the observers too |

A receiver with `cc-len8-dlc off` delivers DLC 9..15 as length 8; a sender with `cc-len8-dlc off`
puts DLC 8 on the bus for a frame with `len8_dlc` 9..15. The confirmation of such a frame is
compared without its `len8_dlc`.

## Channel restart and device recovery

Same wiring as for the transmit window: both channels of the device on one terminated bus, no other
node acknowledges. Unplug other CANcase XL devices. The script sends at 500 kbit/s, resets the device
on USB, unbinds and binds the driver and leaves the interfaces DOWN:

```sh
sudo python3 tools/recovery_test.py --dut can123456_1 can123456_2
```

| Section | Content |
|---|---|
| `check` | 20 frames in each direction; when it fails, the other sections are left out |
| `receipt` | one receipt is dropped. After a single frame: restart at the receipt deadline, error frame with `CAN_ERR_TX_TIMEOUT` and `CAN_ERR_RESTARTED`, the frame counts in `tx_dropped`, the same sockets transfer 200 frames per direction afterwards. In a stream at full rate: restart at the next receipt, the sender goes on, every sent frame is in `tx_packets` or `tx_dropped` |
| `limit` | every receipt is dropped: three restarts five seconds apart, then the channel stays stopped; four full windows were on the bus in order; down/up brings the channel back |
| `fault` | device fault while both channels send to each other at full rate: recovery without a USB reset, both interfaces keep index and state UP, one error frame `CAN_ERR_RESTARTED` per socket, traffic goes on with the same sockets |
| `reload` | the same with a failing first way: USB reset by the driver, image loaded again |
| `usbreset` | USB reset through usbfs under the same traffic: the driver stays bound and loads the image again |
| `attempts` | three faults are recovered, the fourth within the minute leaves the device faulted; `unbind` and `bind` bring it back |
| `giveup` | every attempt fails: faulted after three attempts; `unbind` and `bind` bring the device back |
| `unplug` | not in the default list, needs a person: both channels send to each other at full rate, the script asks to unplug the device and waits until the interfaces are gone: both senders end, the driver recovers nothing; then it asks to plug the device into the same port: the module loads the image, 200 frames per direction |

`--only` selects sections. `usbreset` and `unplug` run with every build. The other sections need a
module built with the fault injection and are skipped without it:

```sh
make -C kernel XL_TEST=1
sudo rmmod cancasexl
sudo insmod kernel/cancasexl.ko
```

`modinfo kernel/cancasexl.ko` shows `test_build: fault injection` and the parameter `test_fault` for
such a build (codes in README.md). Do not install it.

`tools/xl_capture.py` runs on Windows with the vendor driver, python-can and USBPcap. `flush` records
the USB traffic of a fixed sequence of XL API calls (queued frames without acknowledge,
`xlCanFlushTransmitQueue`, `xlDeactivateChannel`, `xlActivateChannel`) together with a step log;
`dump` lists the transfers of a capture per endpoint. The capture needs administrator rights.
Captures stay outside the repository.

Other test modules expose `--help`: `kernel_errors`, `kernel_filters`, and `kernel_diagnose`.
Error tests deliberately interrupt communication and require the wiring described in their options.
Python transport/bridge modules are included as dependencies of the test tools, not as a replacement for the kernel driver.

Always write generated results outside the repository. No recorded fixtures, traffic dumps or historical reports are included.

## Hardware timestamps

See [TIMESTAMPS.md](TIMESTAMPS.md) for the 0.1.16 raw RX/TX timestamp test.
