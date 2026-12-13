#!/usr/bin/env python3
"""Hardware test for Classical CAN frames with a raw DLC of 9..15 (driver 0.1.21 and later).

Run as root:
    dlc_test.py --dut can123456_1 can123456_2 [--observer can0 can1]

Both channels of the CANcase XL share one terminated bus. Each channel sends to the other one:
standard and extended identifiers, data and remote frames, DLC 0..15, with `cc-len8-dlc` on and
off on either side. A load section follows: both channels send at once, DLC 0..15 in turn.

Observers are channels of another adapter on the same bus. They are set to listen-only and must
see every frame with its length. An observer that sees nothing of the bus check is left out.

The script sends on the bus at 500 kbit/s, leaves the interfaces DOWN and sets `cc-len8-dlc` and
`listen-only` back to what it found.

    --count N   frames per direction in the load section (default 3200)
"""
import argparse
import errno
import os
import queue
import socket
import struct
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bittiming_listen_test import R, down, info, ip  # noqa: E402

CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG = 0x80000000, 0x40000000, 0x20000000
MSG_CONFIRM = 0x800
SO_RCVBUFFORCE = 33
RATE = 500000
SETTLE = 0.5  # seconds between UP and the first frame: an observer may take that long to listen
LEN8, LISTEN = "CC-LEN8-DLC", "LISTEN-ONLY"
COUNTERS = ("tx_packets", "tx_bytes", "rx_packets", "rx_bytes", "tx_dropped", "rx_dropped", "tx_errors", "rx_errors")


def pack(can_id, length, len8_dlc, data):
    """struct can_frame: identifier with flags, length, two reserved bytes, raw DLC, eight data bytes."""
    return struct.pack("<IBBBB8s", can_id, length, 0, 0, len8_dlc, bytes(data))


def request(can_id, dlc, data):
    """The frame as a sender hands it to the socket: a DLC above 8 goes into len8_dlc."""
    length = min(dlc, 8)
    return pack(can_id, length, dlc if dlc > 8 else 0, b"" if can_id & CAN_RTR_FLAG else data[:length])


def on_bus(dlc, tx_len8):
    """DLC on the bus: a sender without cc-len8-dlc sends its length."""
    return dlc if tx_len8 else min(dlc, 8)


def received(can_id, wire, data, rx_len8):
    """The frame as a receiver hands it to the socket: the raw DLC only with cc-len8-dlc."""
    length = min(wire, 8)
    return pack(can_id, length, wire if rx_len8 and wire > 8 else 0, b"" if can_id & CAN_RTR_FLAG else data[:length])


def show(raw):
    can_id, length, _, _, len8 = struct.unpack_from("<IBBBB", raw)
    kind = ("x" if can_id & CAN_EFF_FLAG else "") + (" RTR" if can_id & CAN_RTR_FLAG else "")
    return f"{can_id & 0x1FFFFFFF:X}{kind} len {length} len8_dlc {len8} data {raw[8:].hex()}"


def differs(got, want):
    return f"expected {show(want)}, got {show(got[0]) if got else 'nothing'}"


def cases():
    """(identifier with flags, DLC, data): 64 frames."""
    out = []
    for ext in (0, CAN_EFF_FLAG):
        for rtr in (0, CAN_RTR_FLAG):
            for dlc in range(16):
                base = (0x18DA0600 if ext else 0x600) + (0x20 if rtr else 0)
                out.append((base + dlc | ext | rtr, dlc, bytes((dlc * 17 + k * 3 + 1) & 0xFF for k in range(8))))
    return out


def numbered(seq, sender):
    """Frame number seq of one sender in the load section, DLC 0..15 in turn. The identifiers of
    both senders interleave, so neither wins every arbitration."""
    data = struct.pack("<I", seq) + bytes([seq % 16, 0x55, 0xAA, sender])
    return request(0x100 + ((seq & 0x1FF) << 1) + sender, seq % 16, data)


def without_raw_dlc(raw):
    return raw[:7] + b"\0" + raw[8:]


def counters(iface):
    out = {}
    for name in COUNTERS:
        with open(f"/sys/class/net/{iface}/statistics/{name}") as f:
            out[name] = int(f.read())
    return out


def delta(after, before):
    return {name: after[name] - before[name] for name in after}


def modes(iface):
    return set(info(iface)[0].get("ctrlmode", []))


def setup(iface, len8=False, observer=False):
    """Brings the interface UP at 500 kbit/s. An observer listens only."""
    down(iface)
    args = ["link", "set", iface, "type", "can", "bitrate", str(RATE), "restart-ms", "0",
            "listen-only", "on" if observer else "off"]
    if not observer:
        args += ["cc-len8-dlc", "on" if len8 else "off"]
    ip(*args)
    ip("link", "set", iface, "up")


def restore(iface, found, observer):
    down(iface)
    args = ["link", "set", iface, "type", "can", "listen-only", "on" if LISTEN in found else "off"]
    if not observer:
        args += ["cc-len8-dlc", "on" if LEN8 in found else "off"]
    ip(*args)


def healthy(name, ifaces):
    for iface in ifaces:
        can, _ = info(iface)
        counter = can.get("berr_counter", {"tx": 0, "rx": 0})
        R.check(f"{name}: {iface} error-active, error counters zero",
                can.get("state") == "ERROR-ACTIVE" and counter == {"tx": 0, "rx": 0},
                f"state {can.get('state')}, counters {counter}")


class Port:
    """Raw CAN socket with a reader thread: received frames, own confirmed frames and error frames
    apart, each as the 16 bytes of struct can_frame."""

    def __init__(self, iface):
        self.iface = iface
        self.rx, self.echo, self.errors = queue.Queue(), queue.Queue(), queue.Queue()
        self.sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        self.sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_ERR_FILTER, 0x1FFFFFFF)
        self.sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_RECV_OWN_MSGS, 1)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, SO_RCVBUFFORCE, 16 << 20)
        except OSError:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16 << 20)
        self.sock.bind((iface,))
        self.sock.settimeout(0.1)
        self._stop = False
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop:
            try:
                data, _, flags, _ = self.sock.recvmsg(16)
            except TimeoutError:
                continue
            except OSError as exc:
                if exc.errno in (errno.ENETDOWN, errno.EAGAIN):
                    time.sleep(0.01)
                    continue
                return
            if struct.unpack_from("<I", data)[0] & CAN_ERR_FLAG:
                self.errors.put(data)
            else:
                (self.echo if flags & MSG_CONFIRM else self.rx).put(data)

    def send(self, raw, timeout=5.0):
        """Hands one frame to the socket; waits while the transmit queue is full."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.sock.send(raw)
                return
            except TimeoutError:
                pass
            except OSError as exc:
                if exc.errno != errno.ENOBUFS:
                    raise
                time.sleep(0.0002)
            if time.monotonic() > deadline:
                raise RuntimeError(f"{self.iface}: transmit queue stayed full for {timeout:.0f} s")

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


def close_all(ports):
    for port in ports:
        port.close()


def first_bad(got, want):
    """Text for the first place where two frame lists differ, or None."""
    for index, (g, w) in enumerate(zip(got, want)):
        if g != w:
            return f"frame {index}: expected {show(w)}, got {show(g)}"
    if len(got) != len(want):
        return f"{len(got)} of {len(want)} frames"
    return None


def exchange(name, tx, rx, observers, tx_len8, rx_len8, frames):
    """tx sends the frames one by one. Checked for every frame: the confirmed frame of the sender,
    the frame of the receiver and the frame of every observer."""
    for port in (tx, rx, *observers):
        port.clear()
    before = {port.iface: counters(port.iface) for port in (tx, rx)}
    bad = {"receipt": [], "receiver": []}
    bad.update({port.iface: [] for port in observers})
    payload = sent = silent = 0
    for can_id, dlc, data in frames:
        raw = request(can_id, dlc, data)
        wire = on_bus(dlc, tx_len8)
        tx.send(raw)
        sent += 1
        if not can_id & CAN_RTR_FLAG:
            payload += min(dlc, 8)
        echo, got = Port.take(tx.echo, 1, 2.0), Port.take(rx.rx, 1, 2.0)
        # The confirmed frame is the frame of the socket. Without cc-len8-dlc the driver does not
        # read its len8_dlc, so that byte is left out of the comparison.
        if echo != [raw] and (tx_len8 or not echo or without_raw_dlc(echo[0]) != without_raw_dlc(raw)):
            bad["receipt"].append(differs(echo, raw))
        want = received(can_id, wire, data, rx_len8)
        if got != [want]:
            bad["receiver"].append(differs(got, want))
        want = received(can_id, wire, data, False)
        for port in observers:
            seen = Port.take(port.rx, 1, 2.0)
            # An observer need not clear the data bytes of a remote frame.
            if not seen or seen[0][:8] != want[:8] or (not can_id & CAN_RTR_FLAG and seen[0] != want):
                bad[port.iface].append(differs(seen, want))
        silent = silent + 1 if not echo and not got else 0
        if silent == 3:
            break
    time.sleep(0.2)
    count = len(frames)
    R.check(f"{name}: all {count} frames sent", sent == count,
            "" if sent == count else f"stopped after {sent}: three frames in a row without receipt and without reception")
    R.check(f"{name}: receipts as sent", not bad["receipt"],
            f"{len(bad['receipt'])} of {sent}, first: {bad['receipt'][0]}" if bad["receipt"] else f"{sent} frames")
    R.check(f"{name}: receiver has length, raw DLC and data", not bad["receiver"],
            f"{len(bad['receiver'])} of {sent}, first: {bad['receiver'][0]}" if bad["receiver"] else f"{sent} frames")
    for port in observers:
        R.check(f"{name}: observer {port.iface} has length and data", not bad[port.iface],
                f"{len(bad[port.iface])} of {sent}, first: {bad[port.iface][0]}" if bad[port.iface] else f"{sent} frames")
    extra = Port.pending(tx.rx) + Port.pending(rx.rx) + Port.pending(rx.echo) + Port.pending(tx.echo)
    for port in observers:
        extra += Port.pending(port.rx)
    R.check(f"{name}: no further frame", not extra, f"{len(extra)}, first: {show(extra[0])}" if extra else "")
    errors = Port.pending(tx.errors) + Port.pending(rx.errors)
    R.check(f"{name}: no error frame", not errors, f"{len(errors)}, first: {errors[0].hex()}" if errors else "")
    change = {port.iface: delta(counters(port.iface), before[port.iface]) for port in (tx, rx)}
    want = {name_: 0 for name_ in COUNTERS}
    R.check(f"{name}: statistics of the sender", change[tx.iface] == {**want, "tx_packets": sent, "tx_bytes": payload},
            f"{change[tx.iface]}, expected {sent} frames with {payload} bytes")
    R.check(f"{name}: statistics of the receiver", change[rx.iface] == {**want, "rx_packets": sent, "rx_bytes": payload},
            f"{change[rx.iface]}, expected {sent} frames with {payload} bytes")
    return sent == count and not bad["receipt"] and not bad["receiver"]


def section_bus(duts, observers):
    """A few frames with DLC 0..8 in each direction. Returns the observers on this bus, or None
    when the two channels have no clean traffic."""
    print("== bus check: both channels exchange frames with DLC 0..8, cc-len8-dlc off")
    frames = [(0x7E0 + dlc, dlc, bytes(range(0x10, 0x18))) for dlc in range(9)]
    ports = []
    try:
        for iface in observers:
            setup(iface, observer=True)
        for iface in duts[::-1]:
            setup(iface)
        ports = [Port(iface) for iface in duts + observers]
        time.sleep(SETTLE)
        a, b, watch = ports[0], ports[1], ports[2:]
        good = exchange(f"bus check {a.iface} -> {b.iface}", a, b, [], False, False, frames)
        seen = {port.iface: len(Port.pending(port.rx)) for port in watch}
        good = exchange(f"bus check {b.iface} -> {a.iface}", b, a, [], False, False, frames) and good
        for port in watch:
            seen[port.iface] += len(Port.pending(port.rx))
        healthy("bus check", duts)
        on = []
        for iface in observers:
            if seen[iface] == 2 * len(frames):
                on.append(iface)
            elif good and seen[iface] == 0:
                R.skip(f"observer {iface}", "saw nothing of the bus check: not on this bus")
            elif good:
                R.check(f"observer {iface}: sees the bus check", False, f"{seen[iface]} of {2 * len(frames)} frames")
        return on if good else None
    finally:
        close_all(ports)
        for iface in duts + observers:
            down(iface)


def section_modes(duts, observers, len8):
    text = ", ".join(f"{iface} {'on' if on else 'off'}" for iface, on in zip(duts, len8))
    print(f"== cc-len8-dlc: {text}; standard and extended, data and remote frames, DLC 0..15")
    ports = []
    try:
        for iface in observers:
            setup(iface, observer=True)
        for iface, on in list(zip(duts, len8))[::-1]:
            setup(iface, len8=on)
            R.check(f"{iface}: cc-len8-dlc {'on' if on else 'off'} set", (LEN8 in modes(iface)) == on, f"{sorted(modes(iface))}")
        ports = [Port(iface) for iface in duts + observers]
        time.sleep(SETTLE)
        for tx, rx in ((0, 1), (1, 0)):
            name = (f"{duts[tx]} ({'on' if len8[tx] else 'off'}) -> {duts[rx]} ({'on' if len8[rx] else 'off'})")
            exchange(name, ports[tx], ports[rx], ports[2:], len8[tx], len8[rx], cases())
        healthy(f"cc-len8-dlc {text}", duts)
    finally:
        close_all(ports)
        for iface in duts + observers:
            down(iface)


def section_load(duts, observers, count):
    print(f"== load: both channels send {count} frames at once, DLC 0..15 in turn, cc-len8-dlc on")
    ports = []
    try:
        for iface in observers:
            setup(iface, observer=True)
        for iface in duts[::-1]:
            setup(iface, len8=True)
        ports = [Port(iface) for iface in duts + observers]
        time.sleep(SETTLE)
        before = {iface: counters(iface) for iface in duts}
        failures = [None, None]

        def send(index):
            try:
                for seq in range(count):
                    ports[index].send(numbered(seq, index), timeout=10.0)
            except Exception as exc:  # reported below: this runs in a thread
                failures[index] = exc

        threads = [threading.Thread(target=send, args=(index,), daemon=True) for index in (0, 1)]
        deadline = time.monotonic() + 10 + 2 * count * 160 / RATE * 3
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(max(0.1, deadline - time.monotonic()))
        payload = sum(min(seq % 16, 8) for seq in range(count))
        for index in (0, 1):
            other = 1 - index
            name = f"load {duts[index]} -> {duts[other]}"
            R.check(f"{name}: sender finished", failures[index] is None and not threads[index].is_alive(), repr(failures[index]))
            echo = Port.take(ports[index].echo, count, max(0.1, deadline - time.monotonic()))
            got = Port.take(ports[other].rx, count, max(0.1, deadline - time.monotonic()))
            want = [numbered(seq, index) for seq in range(count)]
            R.check(f"{name}: {count} receipts in order as sent", first_bad(echo, want) is None, first_bad(echo, want) or "")
            R.check(f"{name}: {count} frames received in order with their raw DLC", first_bad(got, want) is None,
                    first_bad(got, want) or "")
        for port in ports[2:]:
            seen = Port.take(port.rx, 2 * count, 2.0)
            for index in (0, 1):
                mine = [raw for raw in seen if (struct.unpack_from("<I", raw)[0] & 1) == index]
                want = [without_raw_dlc(numbered(seq, index)) for seq in range(count)]
                R.check(f"load: observer {port.iface} has the {count} frames of {duts[index]} in order",
                        first_bad(mine, want) is None, first_bad(mine, want) or "")
        time.sleep(0.2)
        extra = [raw for port in ports for q in (port.rx, port.echo) for raw in Port.pending(q)]
        R.check("load: no further frame", not extra, f"{len(extra)}, first: {show(extra[0])}" if extra else "")
        errors = Port.pending(ports[0].errors) + Port.pending(ports[1].errors)
        R.check("load: no error frame", not errors, f"{len(errors)}, first: {errors[0].hex()}" if errors else "")
        want = {name: 0 for name in COUNTERS}
        want.update(tx_packets=count, rx_packets=count, tx_bytes=payload, rx_bytes=payload)
        for iface in duts:
            change = delta(counters(iface), before[iface])
            R.check(f"load: statistics of {iface}", change == want, f"{change}, expected {count} frames with {payload} bytes each way")
        healthy("load", duts)
    finally:
        close_all(ports)
        for iface in duts + observers:
            down(iface)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dut", nargs=2, required=True, metavar="IFACE", help="both channels of the CANcase XL")
    parser.add_argument("--observer", nargs="*", default=[], metavar="IFACE", help="channels of another adapter on the same bus")
    parser.add_argument("--count", type=int, default=3200, help="frames per direction in the load section")
    args = parser.parse_args()
    if os.geteuid():
        sys.exit("run as root: the script configures the interfaces")
    found = {}
    try:
        for iface in args.dut + args.observer:
            down(iface)
            found[iface] = modes(iface)
        observers = section_bus(args.dut, args.observer)
        if observers is None:
            print("bus check failed: the other sections are left out")
        else:
            for len8 in ((True, True), (True, False), (False, True), (False, False)):
                section_modes(args.dut, observers, len8)
            section_load(args.dut, observers, args.count)
    except Exception as exc:
        traceback.print_exc()
        R.check("run without exception", False, repr(exc))
    finally:
        for iface, before in found.items():
            try:
                restore(iface, before, iface in args.observer)
            except Exception as exc:
                R.check(f"{iface}: settings restored", False, repr(exc))
    for iface, before in found.items():
        R.check(f"{iface}: DOWN, cc-len8-dlc and listen-only as found",
                modes(iface) & {LEN8, LISTEN} == before & {LEN8, LISTEN} and info(iface)[0].get("state") == "STOPPED",
                f"{sorted(modes(iface))}, state {info(iface)[0].get('state')}")
    print(f"\n{R.count} checks, {len(R.failed)} failed, {len(R.skipped)} skipped")
    for name in R.failed:
        print(f"  FAILED: {name}")
    sys.exit(1 if R.failed else 0)


if __name__ == "__main__":
    main()
