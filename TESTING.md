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
image and renames it back. With `--replug` it also asks to unplug and replug the device:

```sh
sudo python3 tools/device_test.py --dut can123456_1 can123456_2 --peer can0 --replug
```

`--module kernel/cancasexl.ko --image kernel/firmware/cancasexl-8.7.16.bin` tests a build that is
not installed: the module is loaded with `insmod`, the image is offered through the search path of
the firmware loader (`/sys/module/firmware_class/parameters/path`), which the script restores.
`--only reload,unbind,rmmod,reset,image,replug` selects sections.

`tools/usb_probe.c` is the usbfs tool the measurements for 0.2.0 were taken with (firmware state,
USB reset, pipelined transmission, boot code download). Release the driver from the device before
using it; `cc -O2 -o usb_probe tools/usb_probe.c` builds it, without arguments it prints its commands.

Other test modules expose `--help`: `kernel_errors`, `kernel_filters`, and `kernel_diagnose`.
Error tests deliberately interrupt communication and require the wiring described in their options.
Python transport/bridge modules are included as dependencies of the test tools, not as a replacement for the kernel driver.

Always write generated results outside the repository. No recorded fixtures, traffic dumps or historical reports are included.

## Hardware timestamps

See [TIMESTAMPS.md](TIMESTAMPS.md) for the 0.1.16 raw RX/TX timestamp test.
