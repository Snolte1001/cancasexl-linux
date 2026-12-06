#!/usr/bin/env python3
"""Hardware test for bit timing and listen-only mode (driver 0.1.23).

Run as root:
    bittiming_listen_test.py --dut can123456_1 can123456_2 --peer can0 can1

All four interfaces share one terminated bus and nothing else is connected. The peers are two
channels of a different CAN adapter: a bit rate counts as correct only when a foreign controller
understands it, and the second peer supplies the acknowledge the listen-only test needs.
The script configures the interfaces with `ip`, sends on all of them and leaves them DOWN.
"""
import argparse
import errno
import json
import queue
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback

CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG = 0x80000000, 0x40000000, 0x20000000
MSG_CONFIRM = 0x800
RATES = [5000, 10000, 20000, 33333, 50000, 62500, 83333, 100000, 125000, 250000, 500000, 800000, 1000000]
# Explicit settings for the device under test; the peer keeps its default timing for the bit rate.
# Segments are given as SocketCAN takes them: tq in ns, prop-seg, phase-seg1, phase-seg2, sjw.
TIMINGS = [
    (500000, ["bitrate", "500000", "sample-point", "0.625"]),
    (500000, ["bitrate", "500000", "sample-point", "0.750"]),
    (500000, ["bitrate", "500000", "sample-point", "0.800"]),
    (500000, ["bitrate", "500000", "sample-point", "0.875", "sjw", "2"]),
    (500000, ["tq", "250", "prop-seg", "1", "phase-seg1", "3", "phase-seg2", "3", "sjw", "1"]),   # fixed profile up to 0.1.22
    (500000, ["tq", "125", "prop-seg", "8", "phase-seg1", "4", "phase-seg2", "3", "sjw", "3"]),
    (1000000, ["tq", "125", "prop-seg", "2", "phase-seg1", "3", "phase-seg2", "2", "sjw", "2"]),  # fixed profile up to 0.1.22
    (250000, ["tq", "500", "prop-seg", "2", "phase-seg1", "3", "phase-seg2", "2", "sjw", "2"]),   # fixed profile up to 0.1.22
    (125000, ["tq", "1000", "prop-seg", "2", "phase-seg1", "3", "phase-seg2", "2", "sjw", "2"]),  # fixed profile up to 0.1.22
    (100000, ["tq", "500", "prop-seg", "8", "phase-seg1", "8", "phase-seg2", "3", "sjw", "3"]),   # TSEG1 16, the maximum
    (50000, ["tq", "1250", "prop-seg", "3", "phase-seg1", "4", "phase-seg2", "8", "sjw", "4"]),   # TSEG2 8, SJW 4, the maxima
]
# Outside the limits of the controller: the CAN core must refuse these.
REFUSED = [
    ["tq", "250", "prop-seg", "16", "phase-seg1", "8", "phase-seg2", "7", "sjw", "4"],            # TSEG1 24
    ["tq", "500", "prop-seg", "2", "phase-seg1", "4", "phase-seg2", "9", "sjw", "1"],             # TSEG2 9
    ["bitrate", "2000000"],                                                                       # above 1 Mbit/s
]


class Report:
    def __init__(self):
        self.failed, self.count, self.skipped = [], 0, []

    def check(self, name, ok, detail=""):
        self.count += 1
        if ok:
            print(f"  OK    {name}" + (f"  ({detail})" if detail else ""), flush=True)
        else:
            print(f"  FAIL  {name}" + (f": {detail}" if detail else ""), flush=True)
            self.failed.append(name)
        return ok

    def skip(self, name, reason):
        print(f"  SKIP  {name}: {reason}", flush=True)
        self.skipped.append(name)


R = Report()


def ip(*args):
    done = subprocess.run(["ip", *args], capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"ip {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout


def down(iface):
    ip("link", "set", iface, "down")


def configure(iface, timing, listen_only=False, peer=False):
    """timing: bit rate or a list of ip arguments. Brings the interface UP."""
    down(iface)
    args = timing if isinstance(timing, list) else ["bitrate", str(timing)]
    args = ["link", "set", iface, "type", "can", *args, "listen-only", "on" if listen_only else "off", "restart-ms", "0"]
    if peer:
        args += ["berr-reporting", "on"]
    ip(*args)
    ip("link", "set", iface, "up")


def info(iface):
    data = json.loads(ip("-details", "-statistics", "-json", "link", "show", iface))[0]
    return data["linkinfo"]["info_data"], data["stats64"]


def timing_text(iface):
    bt = info(iface)[0]["bittiming"]
    return (f"{bt['bitrate']} bit/s brp {bt['brp']} tseg1 {bt['prop_seg'] + bt['phase_seg1']} "
            f"tseg2 {bt['phase_seg2']} sjw {bt['sjw']} sp {bt['sample_point']}")


class Frame:
    def __init__(self, can_id, data=b"", ext=False, rtr=False, dlc=None):
        self.id, self.data, self.ext, self.rtr = can_id, bytes(data), ext, rtr
        self.dlc = len(data) if dlc is None else dlc

    def pack(self):
        can_id = self.id | (CAN_EFF_FLAG if self.ext else 0) | (CAN_RTR_FLAG if self.rtr else 0)
        return struct.pack("<IB3x8s", can_id, self.dlc, self.data)

    def key(self):
        return (self.id, self.ext, self.rtr, self.dlc, b"" if self.rtr else self.data)

    def __repr__(self):
        return f"{self.id:X}{'x' if self.ext else ''}{' RTR' if self.rtr else ''} [{self.dlc}] {self.data.hex()}"


class Port:
    """Raw CAN socket with a reader thread: received frames, own echoes and error frames apart."""

    def __init__(self, iface):
        self.iface = iface
        self.rx, self.echo, self.errors = queue.Queue(), queue.Queue(), queue.Queue()
        self.sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        self.sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_ERR_FILTER, 0x1FFFFFFF)
        self.sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_RECV_OWN_MSGS, 1)
        self.sock.bind((iface,))
        self.sock.settimeout(0.1)
        self._stop = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop:
            try:
                data, _, flags, _ = self.sock.recvmsg(16)
            except (socket.timeout, TimeoutError):
                continue
            except OSError as exc:
                if exc.errno in (errno.ENETDOWN, errno.EAGAIN):
                    time.sleep(0.01)
                    continue
                return
            can_id, length = struct.unpack_from("<IB", data, 0)
            if can_id & CAN_ERR_FLAG:
                self.errors.put((can_id & 0x1FFFFFFF, data[8:16]))
                continue
            ext, rtr = bool(can_id & CAN_EFF_FLAG), bool(can_id & CAN_RTR_FLAG)
            frame = Frame(can_id & (0x1FFFFFFF if ext else 0x7FF), b"" if rtr else data[8:8 + length], ext, rtr, dlc=length)
            (self.echo if flags & MSG_CONFIRM else self.rx).put(frame)

    def send(self, frame, timeout=5.0):
        raw, deadline = frame.pack(), time.monotonic() + timeout
        while True:
            try:
                self.sock.send(raw)
                return
            except OSError as exc:
                if exc.errno != errno.ENOBUFS or time.monotonic() > deadline:
                    raise
                time.sleep(0.0005)

    @staticmethod
    def take(q, count, timeout):
        out, deadline = [], time.monotonic() + timeout
        while len(out) < count:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                out.append(q.get(timeout=left))
            except queue.Empty:
                break
        return out

    @staticmethod
    def pending(q):
        out = []
        while True:
            try:
                out.append(q.get_nowait())
            except queue.Empty:
                return out

    def clear(self):
        for q in (self.rx, self.echo, self.errors):
            self.pending(q)

    def close(self):
        self._stop = True
        self._thread.join(1)
        self.sock.close()


def sample_frames(base):
    out = [Frame(base + i, bytes((i * 17 + k) & 0xFF for k in range(i))) for i in range(9)]
    out += [Frame(0x18DA0000 + base + i, bytes([i, 0xA5, 0x5A, i ^ 0xFF][:i]), ext=True) for i in range(5)]
    out += [Frame(base + 0x20, rtr=True, dlc=4), Frame(0x1ABCDE00 + base, ext=True, rtr=True, dlc=8)]
    out += [Frame(0x7FF, b"\xff" * 8), Frame(0x000, b"\x00" * 8), Frame(0x1FFFFFFF, b"\x55" * 8, ext=True),
            Frame(0x555, b"\xaa" * 8)]
    return out


def exchange(name, tx, rx, frames, rate):
    """Send frames, expect them in order at the receiver and confirmed to the sender."""
    timeout = 3.0 + len(frames) * 160 / rate * 3
    for frame in frames:
        tx.send(frame, timeout)
    got = Port.take(rx.rx, len(frames), timeout)
    echo = Port.take(tx.echo, len(frames), timeout)
    want = [f.key() for f in frames]
    detail = "" if [g.key() for g in got] == want else f"{len(got)} of {len(frames)} received, first {got[:1]}"
    R.check(f"{name}: {len(frames)} frames received in order", not detail, detail)
    R.check(f"{name}: every frame confirmed to the sender", [e.key() for e in echo] == want, f"{len(echo)} of {len(frames)}")


def quiet(name, ports):
    """No error frame, no stray frame, controller error-active with counters at zero."""
    time.sleep(0.05)
    for port in ports:
        errors, stray = Port.pending(port.errors), Port.pending(port.rx) + Port.pending(port.echo)
        can, _ = info(port.iface)
        counter = can.get("berr_counter", {"tx": 0, "rx": 0})
        ok = not errors and not stray and can.get("state") == "ERROR-ACTIVE" and counter == {"tx": 0, "rx": 0}
        R.check(f"{name}: {port.iface} without error", ok,
                f"state {can.get('state')}, counters {counter}, {len(errors)} error frames"
                + (f" first {errors[0][0]:#x} {errors[0][1].hex()}" if errors else "") + f", {len(stray)} stray frames")


def section_rates(duts, peers, rates):
    print("== bit rates: each device channel against a foreign controller, the other two channels DOWN")
    for rate in rates:
        try:
            configure(peers[0], rate, peer=True)
            peer_timing = timing_text(peers[0])
        except RuntimeError as exc:
            R.skip(f"{rate} bit/s", f"peer refuses the bit rate ({exc})")
            down(peers[0])
            continue
        for dut in duts:
            name = f"{rate} bit/s {dut}"
            try:
                configure(dut, rate)
            except RuntimeError as exc:
                R.check(f"{name}: configured", False, str(exc))
                continue
            print(f"  {dut}: {timing_text(dut)} | {peers[0]}: {peer_timing}")
            a, b = Port(dut), Port(peers[0])
            try:
                exchange(f"{name} -> peer", a, b, sample_frames(0x100), rate)
                exchange(f"{name} <- peer", b, a, sample_frames(0x300), rate)
                quiet(name, (a, b))
            finally:
                a.close(); b.close(); down(dut)
        down(peers[0])


def section_timings(duts, peers):
    print("== explicit bit timing on the device, default timing on the peer")
    for rate, args in TIMINGS:
        configure(peers[0], rate, peer=True)
        for dut in duts:
            name = f"{dut} {' '.join(args)}"
            try:
                configure(dut, list(args))
            except RuntimeError as exc:
                R.check(f"{name}: accepted", False, str(exc))
                continue
            if not R.check(f"{name}: accepted with the requested bit rate", info(dut)[0]["bittiming"]["bitrate"] == rate,
                           timing_text(dut)):
                down(dut)
                continue
            a, b = Port(dut), Port(peers[0])
            try:
                exchange(f"{name} -> peer", a, b, sample_frames(0x100), rate)
                exchange(f"{name} <- peer", b, a, sample_frames(0x300), rate)
                quiet(name, (a, b))
            finally:
                a.close(); b.close(); down(dut)
        down(peers[0])
    for args in REFUSED:
        for dut in duts:
            name = f"{dut} {' '.join(args)}"
            try:
                ip("link", "set", dut, "type", "can", *args)
            except RuntimeError as exc:
                R.check(f"{name}: refused", True, str(exc).split(": ", 1)[-1][:80])
            else:
                R.check(f"{name}: refused", False, timing_text(dut))


def section_load(duts, peers, count):
    print(f"== load: {count} frames in each direction at 500 kbit/s and 1 Mbit/s")
    for rate in (500000, 1000000):
        configure(peers[0], rate, peer=True)
        for dut in duts:
            configure(dut, rate)
            a, b = Port(dut), Port(peers[0])
            try:
                frames = [Frame(0x200 + (i & 0xFF), struct.pack("<II", i, i ^ 0xFFFFFFFF)) for i in range(count)]
                started = time.monotonic()
                exchange(f"load {rate} {dut} -> peer", a, b, frames, rate)
                mid = time.monotonic()
                exchange(f"load {rate} {dut} <- peer", b, a, frames, rate)
                print(f"  {dut}: {count / (mid - started):.0f} frames/s sent, {count / (time.monotonic() - mid):.0f} frames/s received")
                quiet(f"load {rate} {dut}", (a, b))
            finally:
                a.close(); b.close(); down(dut)
        down(peers[0])


def section_listen(duts, peers, rate=500000):
    print("== listen-only: the device must not acknowledge and must not transmit")
    sender, helper = peers
    for dut in duts:
        other = [d for d in duts if d != dut]
        for iface in other + [helper]:
            down(iface)
        # Control: in normal mode the device alone acknowledges the sender.
        configure(sender, rate, peer=True)
        configure(dut, rate)
        s, d = Port(sender), Port(dut)
        h = None
        try:
            exchange(f"{dut} normal: acknowledges alone", s, d, [Frame(0x111, b"\x01\x02")], rate)
            configure(dut, rate, listen_only=True)
            R.check(f"{dut}: reports LISTEN-ONLY", "LISTEN-ONLY" in info(dut)[0].get("ctrlmode", []))
            s.clear(); d.clear()
            before = info(dut)[1]["tx"]
            marker = Frame(0x222, b"\x11\x22\x33")
            s.send(marker)
            echo = Port.take(s.echo, 1, 1.0)
            sender_can = info(sender)[0]
            unacked = sender_can.get("state") != "ERROR-ACTIVE" or sender_can.get("berr_counter", {}).get("tx", 0) > 0
            R.check(f"{dut} listening: sender gets no acknowledge", not echo and unacked,
                    f"sender state {sender_can.get('state')}, counters {sender_can.get('berr_counter')}")
            # Whether the controller delivers the unacknowledged frame is a property of the hardware.
            dut_can = info(dut)[0]
            print(f"  {dut} while unacknowledged: {len(Port.pending(d.rx))} frames delivered, {len(Port.pending(d.errors))} error frames, "
                  f"state {dut_can.get('state')}, counters {dut_can.get('berr_counter')}")
            # The device's own transmit request must not reach the bus.
            d.send(Frame(0x333, b"\xde\xad"))
            time.sleep(0.2)
            after = info(dut)[1]["tx"]
            R.check(f"{dut} listening: own frame dropped", after["dropped"] == before["dropped"] + 1
                    and after["packets"] == before["packets"] and not Port.pending(d.echo),
                    f"tx packets {before['packets']} -> {after['packets']}, dropped {before['dropped']} -> {after['dropped']}")
            # A second foreign channel acknowledges: the pending frame and further traffic arrive.
            configure(helper, rate, peer=True)
            h = Port(helper)
            echo = Port.take(s.echo, 1, 3.0)
            R.check(f"{dut} listening: frame completes once another node acknowledges",
                    [e.key() for e in echo] == [marker.key()])
            got = Port.take(d.rx, 1, 2.0)
            R.check(f"{dut} listening: receives the acknowledged frame", [g.key() for g in got] == [marker.key()], f"{got}")
            time.sleep(0.3)
            s.clear(); d.clear(); h.clear()
            frames = sample_frames(0x400)
            for frame in frames:
                s.send(frame)
            got = Port.take(d.rx, len(frames), 3.0)
            R.check(f"{dut} listening: receives {len(frames)} frames in order", [g.key() for g in got] == [f.key() for f in frames],
                    f"{len(got)} received")
            seen = [f for f in Port.pending(h.rx) + Port.pending(s.rx) if f.id == 0x333]
            R.check(f"{dut} listening: its frame never appeared on the bus", not seen and info(dut)[1]["tx"]["packets"] == before["packets"])
            # Back to normal mode: the device acknowledges alone again.
            h.close(); h = None
            down(helper)
            configure(dut, rate)
            time.sleep(0.2)
            s.clear(); d.clear()
            exchange(f"{dut} normal again: acknowledges alone", s, d, [Frame(0x444, b"\x04")], rate)
            exchange(f"{dut} normal again: transmits", d, s, [Frame(0x445, b"\x05")], rate)
        finally:
            s.close(); d.close()
            if h:
                h.close()
            for iface in (dut, sender, helper):
                down(iface)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dut", nargs=2, required=True, metavar="IFACE", help="both channels of the CANcase XL")
    parser.add_argument("--peer", nargs=2, required=True, metavar="IFACE", help="two channels of another adapter on the same bus")
    parser.add_argument("--only", default="rates,timings,load,listen", help="comma list of rates,timings,load,listen")
    parser.add_argument("--count", type=int, default=2000, help="frames per direction in the load section")
    args = parser.parse_args()
    everything = args.dut + args.peer
    sections = dict(rates=lambda: section_rates(args.dut, args.peer, RATES),
                    timings=lambda: section_timings(args.dut, args.peer),
                    load=lambda: section_load(args.dut, args.peer, args.count),
                    listen=lambda: section_listen(args.dut, args.peer))
    for iface in everything:
        down(iface)
    try:
        for name in args.only.split(","):
            try:
                sections[name]()
            except Exception:
                traceback.print_exc()
                R.check(f"section {name} completed", False, "exception")
                for iface in everything:
                    down(iface)
    finally:
        for iface in everything:
            down(iface)
        for iface in args.dut:
            ip("link", "set", iface, "type", "can", "listen-only", "off")
    print(f"== {R.count} checks, {len(R.failed)} failed, {len(R.skipped)} skipped")
    for name in R.failed:
        print(f"   failed: {name}")
    return 1 if R.failed else 0


if __name__ == "__main__":
    sys.exit(main())
