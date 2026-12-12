#!/usr/bin/env python3
"""Hardware test for firmware loading and the driver life cycle (driver 0.2.2).

Run as root:
    device_test.py --dut can123456_1 can123456_2 --peer can0

Both channels of the CANcase XL and one channel of a different CAN adapter share one terminated
bus and nothing else is connected. The script unloads and loads the module, unbinds and binds the
driver, resets the device on USB and offers wrong firmware images. It sends on the bus and leaves
the interfaces DOWN. Other CANcase XL devices must be unplugged.

Since 0.2.2 the driver stays bound during a USB reset and loads the firmware again by itself;
the sections reset and image expect that. tools/recovery_test.py has the checks under traffic.

    --module PATH   use this cancasexl.ko with insmod instead of the installed module
    --image PATH    firmware image to use instead of /lib/firmware/cancasexl/cancasexl-8.7.16.bin
    --replug        also test the cold start: the script asks to unplug and replug the device
    --only LIST     comma list of reload,unbind,rmmod,reset,image,replug
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bittiming_listen_test import R, Frame, Port, configure, down, exchange, ip, quiet, sample_frames  # noqa: E402

USBDEVFS_RESET = 0x5514
DRIVER = "/sys/bus/usb/drivers/cancasexl"
FW_PATH = "/sys/module/firmware_class/parameters/path"
FW_NAME = "cancasexl/cancasexl-8.7.16.bin"
LOADED = "firmware loaded from"
RATE = 500000


def restarts(iface):
    """Restart counter of the CAN interface: bus-off restarts, channel restarts and recoveries."""
    link = json.loads(ip("-details", "-statistics", "-json", "link", "show", iface))[0]
    return link["linkinfo"]["info_xstats"]["restarts"]


def is_up(iface):
    with open(f"/sys/class/net/{iface}/flags") as f:
        return bool(int(f.read(), 16) & 1)


def ifindex(iface):
    with open(f"/sys/class/net/{iface}/ifindex") as f:
        return int(f.read())


class Device:
    """The USB device behind the two interfaces. The USB port path survives rebind, reset and replug.
    peer may be None: a test between the two channels of the device."""

    def __init__(self, duts, peer, module):
        self.duts, self.peer, self.module = duts, peer, module
        intf = os.path.realpath(f"/sys/class/net/{duts[0]}/device")
        self.intf, self.usb = os.path.basename(intf), os.path.dirname(intf)
        self.marks = 0

    def present(self):
        return all(os.path.isdir(f"/sys/class/net/{d}") for d in self.duts)

    def wait(self, present, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.present() == present:
                time.sleep(0.3)
                return True
            time.sleep(0.1)
        return False

    def mark(self):
        """Marker in the kernel log; log() returns the driver's lines after it."""
        self.marks += 1
        self.marker = f"cancasexl device_test {os.getpid()}.{self.marks}"
        with open("/dev/kmsg", "w") as f:
            f.write(self.marker + "\n")

    def log(self):
        lines = subprocess.run(["dmesg"], capture_output=True, text=True, check=True).stdout.splitlines()
        for i, line in enumerate(lines):
            if self.marker in line:
                port = os.path.basename(self.usb)
                return [l for l in lines[i + 1:] if "cancasexl" in l or f"usb {port}:" in l]
        return []

    def logged(self, text):
        return sum(text in line for line in self.log())

    def matched(self, pattern):
        return sum(bool(re.search(pattern, line)) for line in self.log())

    def wait_log(self, text, timeout, count=1):
        """True once the driver has logged text count times after the marker."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.logged(text) >= count:
                return True
            time.sleep(0.1)
        return self.logged(text) >= count

    def show(self):
        for line in self.log()[-12:]:
            if "CAN error" not in line:
                print(f"     {line[:180]}")

    def unload(self):
        subprocess.run(["rmmod", "cancasexl"] if self.module else ["modprobe", "-r", "cancasexl"], check=True)

    def load(self):
        subprocess.run(["insmod", self.module] if self.module else ["modprobe", "cancasexl"], check=True)

    def bind(self, name="bind"):
        """True when the driver accepted the write. One write call: a buffered file repeats a failed write on close."""
        fd = os.open(f"{DRIVER}/{name}", os.O_WRONLY)
        try:
            os.write(fd, self.intf.encode())
            return True
        except OSError:
            return False
        finally:
            os.close(fd)

    def reset(self):
        with open(f"{self.usb}/busnum") as f:
            bus = int(f.read())
        with open(f"{self.usb}/devnum") as f:
            dev = int(f.read())
        fd = os.open(f"/dev/bus/usb/{bus:03d}/{dev:03d}", os.O_RDWR)
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        finally:
            os.close(fd)

    def all_down(self):
        for iface in self.duts + ([self.peer] if self.peer else []):
            if os.path.isdir(f"/sys/class/net/{iface}"):
                down(iface)


def talk(dev, name):
    """Both channels against the peer in both directions; everything DOWN afterwards."""
    if not R.check(f"{name}: both interfaces present", dev.present()):
        return
    configure(dev.peer, RATE, peer=True)
    for dut in dev.duts:
        configure(dut, RATE)
        a, b = Port(dut), Port(dev.peer)
        try:
            exchange(f"{name} {dut} -> peer", a, b, sample_frames(0x100), RATE)
            exchange(f"{name} {dut} <- peer", b, a, sample_frames(0x300), RATE)
            quiet(f"{name} {dut}", (a, b))
        finally:
            a.close(); b.close(); down(dut)
    down(dev.peer)


def acknowledged(dev):
    """The peer sends one frame; True when another node acknowledges it."""
    configure(dev.peer, RATE, peer=True)
    port = Port(dev.peer)
    try:
        port.send(Frame(0x7A0, b"\xde\xad"))
        return bool(Port.take(port.echo, 1, 1.0))
    finally:
        port.close(); down(dev.peer)


def running_channel(dev, name, dut):
    configure(dut, RATE)
    time.sleep(0.3)
    R.check(f"{name}: {dut} acknowledges while UP", acknowledged(dev))


def section_reload(dev):
    print("== reload: module removed and loaded while the firmware runs")
    dev.mark()
    dev.unload()
    R.check("reload: interfaces gone after the removal", dev.wait(False, 5))
    dev.load()
    dev.wait(True, 15)
    dev.show()
    R.check("reload: no firmware download", dev.logged(LOADED) == 0)
    version = ""
    if dev.present():
        with open(f"/sys/class/net/{dev.duts[0]}/cancasexl/firmware_version") as f:
            version = f.read().strip()
    R.check("reload: firmware version 8.7.16 in sysfs", version == "8.7.16", version)
    talk(dev, "reload")


def section_unbind(dev):
    print("== unbind: driver released from the device while a channel runs")
    dev.mark()
    running_channel(dev, "unbind", dev.duts[0])
    R.check("unbind: accepted", dev.bind("unbind"))
    R.check("unbind: nobody acknowledges afterwards", not acknowledged(dev))
    R.check("unbind: the channel stop reached the device", dev.logged("hardware stop failed") == 0)
    R.check("bind: accepted", dev.bind())
    dev.wait(True, 15)
    dev.show()
    R.check("bind: no firmware download", dev.logged(LOADED) == 0)
    talk(dev, "bind")


def section_rmmod(dev):
    print("== rmmod: module removed while a channel runs")
    dev.mark()
    running_channel(dev, "rmmod", dev.duts[1])
    dev.unload()
    R.check("rmmod: nobody acknowledges afterwards", not acknowledged(dev))
    R.check("rmmod: the channel stop reached the device", dev.logged("hardware stop failed") == 0)
    dev.load()
    dev.wait(True, 15)
    dev.show()
    talk(dev, "after rmmod")


def section_reset(dev):
    print("== reset: USB reset while a channel runs; the RAM firmware is lost, the driver stays bound, "
          "loads it again and starts the channel")
    dut = dev.duts[0]
    dev.mark()
    running_channel(dev, "reset", dut)
    index, count = [ifindex(d) for d in dev.duts], restarts(dut)
    dev.reset()
    recovered = dev.wait_log("device recovered", 20)
    dev.show()
    R.check("reset: device recovered", recovered)
    R.check("reset: reset seen by the driver, one recovery attempt",
            dev.logged("USB reset from outside") == 1 and dev.matched(r"recovery attempt \d+ of") == 1,
            f"{dev.logged('USB reset from outside')} resets, {dev.matched(r'recovery attempt [0-9]+ of')} attempts")
    R.check("reset: firmware loaded by the module", dev.logged(LOADED) == 1, f"{dev.logged(LOADED)} downloads")
    R.check("reset: the interfaces stay registered", dev.present() and [ifindex(d) for d in dev.duts] == index)
    if dev.present():
        R.check("reset: the channel is UP and counts a restart", is_up(dut) and restarts(dut) == count + 1,
                f"up {is_up(dut)}, restarts {restarts(dut) - count}")
        R.check("reset: the other channel stays DOWN", not is_up(dev.duts[1]))
        R.check(f"reset: {dut} acknowledges again", acknowledged(dev))
        down(dut)
    talk(dev, "after reset")


INSTALLED = os.path.join("/lib/firmware", FW_NAME)
HIDDEN = INSTALLED + ".device_test"


def search_path():
    with open(FW_PATH) as f:
        return f.read().strip()


def set_search_path(path):
    with open(FW_PATH, "wb") as f:
        f.write(path.encode() if path else b"\0")


def hide_image(empty):
    """No image for the firmware loader: neither in the search path nor installed."""
    set_search_path(empty)
    if os.path.exists(INSTALLED):
        os.rename(INSTALLED, HIDDEN)


def section_image(dev, image, work):
    print("== image: altered, truncated and missing firmware image")
    previous = search_path()
    wrong = os.path.join(work, "wrong", FW_NAME)
    empty = os.path.join(work, "empty")
    os.makedirs(os.path.dirname(wrong)); os.makedirs(empty)
    with open(image, "rb") as f:
        data = bytearray(f.read())
    data[1000:1003] = bytes(b ^ 0xFF for b in data[1000:1003])
    with open(wrong, "wb") as f:
        f.write(data)
    try:
        # The search path of the firmware loader comes before the installed image.
        set_search_path(os.path.join(work, "wrong"))
        dev.mark()
        # Boot code is needed: without a driver the USB reset ends the firmware and nothing loads it again.
        R.check("image: unbind accepted", dev.bind("unbind"))
        dev.reset()
        time.sleep(1)
        R.check("image: bind with an altered image fails", not dev.bind())
        R.check("image: altered image refused", dev.logged("is not the image of firmware") == 1 and not dev.present())
        with open(wrong, "wb") as f:
            f.write(data[:1000])
        R.check("image: bind with a truncated image fails", not dev.bind())
        R.check("image: truncated image refused", dev.logged("bytes, expected") == 1 and not dev.present())
        os.remove(wrong)
        hide_image(empty)
        R.check("image: bind without an image fails", not dev.bind())
        R.check("image: the message names the missing image", dev.logged("not available") == 1 and not dev.present())
        dev.show()
    finally:
        if os.path.exists(HIDDEN):
            os.rename(HIDDEN, INSTALLED)
        set_search_path(previous)
    dev.mark()
    if not dev.present():
        R.check("image: bind with the correct image", dev.bind())
    dev.wait(True, 20)
    dev.show()
    R.check("image: firmware loaded by the module", dev.logged(LOADED) == 1)
    talk(dev, "correct image")

    print("== image: USB reset of the bound device without an image; the recovery gives up, a bind with the image brings the device back")
    try:
        hide_image(empty)
        dev.mark()
        dev.reset()
        given_up = dev.wait_log("are used up; replug required", 30)
        dev.show()
        failed = [dev.matched(rf"recovery attempt {k} failed") for k in (1, 2, 3)]
        R.check("image: three recovery attempts fail without an image, then the device stays faulted",
                given_up and failed == [1, 1, 1] and dev.logged("not available") == 3,
                f"failed attempts {failed}, {dev.logged('not available')} times no image")
        R.check("image: the interfaces stay registered", dev.present())
    finally:
        if os.path.exists(HIDDEN):
            os.rename(HIDDEN, INSTALLED)
        set_search_path(previous)
    dev.mark()
    R.check("image: unbind of the faulted device accepted", dev.bind("unbind"))
    R.check("image: bind with the image accepted", dev.bind())
    dev.wait(True, 20)
    dev.show()
    R.check("image: firmware loaded by the module after the bind", dev.logged(LOADED) == 1)
    talk(dev, "after the faulted state")


def section_replug(dev, timeout=600):
    print("== replug: cold start after plugging in")
    dev.mark()
    print(f"\n   >>> NOW: unplug the CANcase XL, wait 3 seconds, plug it into the same port (waiting up to {timeout // 60} minutes)\n",
          flush=True)
    if not R.check("replug: device unplugged", dev.wait(False, timeout)):
        return
    started = time.monotonic()
    while not os.path.isdir(dev.usb) and time.monotonic() - started < timeout:
        time.sleep(0.1)
    seen = time.monotonic()
    R.check("replug: interfaces after plugging in", dev.wait(True, 30), f"{time.monotonic() - seen:.1f} s after enumeration")
    dev.show()
    R.check("replug: firmware loaded by the module", dev.logged(LOADED) == 1)
    with open(f"{dev.usb}/bConfigurationValue") as f:
        R.check("replug: configuration 2", f.read().strip() == "2")
    talk(dev, "after replug")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dut", nargs=2, required=True, metavar="IFACE", help="both channels of the CANcase XL")
    parser.add_argument("--peer", required=True, metavar="IFACE", help="one channel of another adapter on the same bus")
    parser.add_argument("--module", metavar="PATH", help="cancasexl.ko to load with insmod instead of the installed module")
    parser.add_argument("--image", metavar="PATH", help="firmware image to use instead of the installed one")
    parser.add_argument("--replug", action="store_true", help="include the cold start, which needs a replug")
    parser.add_argument("--only", default="reload,unbind,rmmod,reset,image,replug", help="comma list of sections")
    args = parser.parse_args()
    if os.geteuid():
        sys.exit("run as root")
    if os.path.exists(HIDDEN) and not os.path.exists(INSTALLED):
        os.rename(HIDDEN, INSTALLED)  # left behind by an interrupted run
    image = args.image or INSTALLED
    if not os.path.isfile(image):
        sys.exit(f"firmware image {image} not found")
    dev = Device(args.dut, args.peer, args.module)
    search = search_path()
    work = tempfile.mkdtemp(prefix="cancasexl-test-")
    sections = dict(reload=lambda: section_reload(dev), unbind=lambda: section_unbind(dev), rmmod=lambda: section_rmmod(dev),
                    reset=lambda: section_reset(dev), image=lambda: section_image(dev, image, work),
                    replug=lambda: section_replug(dev))
    try:
        if args.image:
            # An image that is not installed is found through the search path of the firmware loader.
            staged = os.path.join(work, "image", FW_NAME)
            os.makedirs(os.path.dirname(staged))
            shutil.copyfile(args.image, staged)
            set_search_path(os.path.join(work, "image"))
        dev.all_down()
        for name in args.only.split(","):
            if name == "replug" and not args.replug:
                continue
            try:
                sections[name]()
            except Exception:
                traceback.print_exc()
                R.check(f"section {name} completed", False, "exception")
            dev.all_down()
    finally:
        dev.all_down()
        set_search_path(search)
        shutil.rmtree(work, ignore_errors=True)
    print(f"== {R.count} checks, {len(R.failed)} failed, {len(R.skipped)} skipped")
    for name in R.failed:
        print(f"   failed: {name}")
    return 1 if R.failed else 0


if __name__ == "__main__":
    sys.exit(main())
