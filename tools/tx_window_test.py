#!/usr/bin/env python3
"""Hardware test for the transmit window and the transmit queue flush (driver 0.2.1 and later).

Run as root:
    tx_window_test.py --dut can123456_1 can123456_2

Both channels of the CANcase XL share one terminated bus. No other node may acknowledge on it:
other adapters are disconnected or their interfaces are DOWN; the script checks this before it
relies on it. It sends on the bus at 500 kbit/s and 1 Mbit/s and
leaves the interfaces DOWN.

    --count N       frames per direction in the order sections (default 20000)
    --seconds S     duration of one throughput measurement (default 5)
    --min-500k N    required frames/s at 500 kbit/s (default 3300)
    --min-1m N      required frames/s at 1 Mbit/s (default 5500)
    --only LIST     comma list of throughput,order,both,noack,stop (default: all of these)
    --short-wait S  seconds the section short waits for the short circuit and for Enter (default 120)
    --short-victim IFACE  section short: only the round in which this channel sends

`check` in the list puts a short exchange between both channels first; when it fails the other
sections are left out.

`--only short` needs a person at the bus: one channel sends at full rate, the script asks for a
short circuit between CAN-H and CAN-L and waits for bus-off, then asks to remove it and to press
Enter. After `ip link set ... type can restart` no frame from before may be on the bus. Two rounds,
one per channel.

`--only busoff` is a separate experiment: both channels send at once, one at 125 kbit/s and one
at 500 kbit/s, until one of them is bus-off. With firmware 8.7.16 the device sets the overrun flag
of an event record on that way. Up to 0.2.1 the driver treated the flag as a device fault and a
reload of the module failed with -110 until a USB reset. From 0.2.2 the flag is counted. Seen in
one of two rounds: no bus-off within 15 s; the 500 kbit/s channel stays error-passive without an
acknowledge, the 125 kbit/s channel gets no receipt and is restarted at its receipt deadline every
five seconds. Such a round is skipped.
"""
import argparse
import errno
import os
import select
import socket
import struct
import sys
import termios
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bittiming_listen_test import R, configure, down, info, ip  # noqa: E402

CAN_ERR_FLAG = 0x20000000
CAN_ERR_CRTL, CAN_ERR_ACK, CAN_ERR_BUSOFF, CAN_ERR_CNT = 0x04, 0x20, 0x40, 0x200
MSG_CONFIRM = 0x800
SO_RCVBUFFORCE = 33
WINDOW = 32  # XL_TX_WINDOW of the driver
COUNTERS = ("tx_packets", "rx_packets", "tx_dropped", "rx_dropped", "tx_errors", "rx_errors", "rx_over_errors")


def numbered(seq, sender):
    """Frame number seq of one sender. The identifiers of both senders interleave, so neither
    wins every arbitration."""
    return struct.pack("<IB3xI4s", 0x100 + ((seq & 0x1FF) << 1) + sender, 8, seq & 0xFFFFFFFF, b"\x55\xaa\x55\xaa")


def counters(iface):
    out = {}
    for name in COUNTERS:
        with open(f"/sys/class/net/{iface}/statistics/{name}") as f:
            out[name] = int(f.read())
    return out


def delta(after, before):
    return {name: after[name] - before[name] for name in after}


def state(iface):
    return info(iface)[0].get("state")


def healthy(name, ifaces, zero=True):
    """zero=False: after a stop under load the other channel reported a receive error counter of 1."""
    for iface in ifaces:
        can, _ = info(iface)
        counter = can.get("berr_counter", {"tx": 0, "rx": 0})
        if zero:
            R.check(f"{name}: {iface} error-active, error counters zero",
                    can.get("state") == "ERROR-ACTIVE" and counter == {"tx": 0, "rx": 0},
                    f"state {can.get('state')}, counters {counter}")
        else:
            R.check(f"{name}: {iface} error-active", can.get("state") == "ERROR-ACTIVE",
                    f"state {can.get('state')}, counters {counter}")


def push(sock, raw, timeout=10.0, halt=None):
    """Hand one frame to the socket; waits while the transmit queue is full. False: halted."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            sock.send(raw)
            return True
        except TimeoutError:
            pass
        except OSError as exc:
            if exc.errno != errno.ENOBUFS:
                raise
            time.sleep(0.0002)
        if halt is not None and halt.is_set():
            return False
        if time.monotonic() > deadline:
            raise RuntimeError(f"transmit queue stayed full for {timeout:.0f} s")


class Stream:
    """One raw socket of an interface. Sends numbered frames and checks two sequences while it
    reads: its own confirmed frames and the frames of the other sender."""

    def __init__(self, iface, sender):
        self.iface, self.sender = iface, sender
        self.sent = self.echo_count = self.rx_count = 0
        self.echo_next = self.rx_next = 0
        self.echo_bad, self.rx_bad, self.errors = [], [], []
        self.tolerate_repeat, self.rx_repeats = False, 0  # a disturbed bus may deliver a frame twice
        self.failure = None
        self.halt = threading.Event()  # ends send()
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
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self):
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
            can_id = struct.unpack_from("<I", data, 0)[0]
            if can_id & CAN_ERR_FLAG:
                self.errors.append((can_id & 0x1FFFFFFF, data[8:16]))
                continue
            seq = struct.unpack_from("<I", data, 8)[0]
            if flags & MSG_CONFIRM:
                if seq != self.echo_next or data != numbered(seq, self.sender):
                    if len(self.echo_bad) < 5:
                        self.echo_bad.append(f"expected {self.echo_next}, got {data.hex()}")
                self.echo_next, self.echo_count = seq + 1, self.echo_count + 1
            else:
                if self.tolerate_repeat and seq + 1 == self.rx_next and data == numbered(seq, 1 - self.sender):
                    self.rx_repeats += 1
                    continue
                if seq != self.rx_next or data != numbered(seq, 1 - self.sender):
                    if len(self.rx_bad) < 5:
                        self.rx_bad.append(f"expected {self.rx_next}, got {data.hex()}")
                self.rx_next, self.rx_count = seq + 1, self.rx_count + 1

    def send(self, count=None):
        """count frames, or without a count until the interface goes down or halt is set."""
        try:
            while (count is None or count > 0) and not self.halt.is_set():
                try:
                    if not push(self.sock, numbered(self.sent, self.sender), halt=self.halt):
                        return
                except OSError as exc:
                    if count is None and exc.errno in (errno.ENETDOWN, errno.ENXIO):
                        return
                    raise
                self.sent += 1
                if count is not None:
                    count -= 1
        except Exception as exc:  # reported by the caller: this runs in a thread
            self.failure = exc

    def close(self):
        self._stop = True
        self._thread.join(1)
        self.sock.close()


def transfer(name, pairs, count, rate, recovering=False):
    """Every (sender, receiver) pair transfers count frames, all pairs at once.
    recovering: a controller comes back from error-passive while it receives; the error frames
    that only report its state are no failure."""
    base = [(tx.echo_count, rx.rx_count) for tx, rx in pairs]
    for tx, rx in pairs:
        tx.echo_bad.clear()
        rx.rx_bad.clear()
    threads = [threading.Thread(target=tx.send, args=(count,)) for tx, _ in pairs]
    start = time.monotonic()
    deadline = start + 10 + len(pairs) * count * 160 / rate * 3
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.1, deadline - time.monotonic()))
    while time.monotonic() < deadline and any(
            tx.echo_count - e < count or rx.rx_count - r < count for (tx, rx), (e, r) in zip(pairs, base)):
        time.sleep(0.02)
    took = time.monotonic() - start
    for (tx, rx), (e, r) in zip(pairs, base):
        label = f"{name} {tx.iface} -> {rx.iface}"
        R.check(f"{label}: sender finished", tx.failure is None, repr(tx.failure))
        R.check(f"{label}: {count} frames received in order", rx.rx_count - r == count and not rx.rx_bad,
                f"{rx.rx_count - r} received in {took:.1f} s" + (f", {rx.rx_bad[0]}" if rx.rx_bad else ""))
        R.check(f"{label}: every frame confirmed in order", tx.echo_count - e == count and not tx.echo_bad,
                f"{tx.echo_count - e} confirmed" + (f", {tx.echo_bad[0]}" if tx.echo_bad else ""))
        tx.failure = None
    for tx, rx in pairs:
        states = [e for e in tx.errors if not e[0] & ~(CAN_ERR_CRTL | CAN_ERR_CNT)] if recovering else []
        bad = [e for e in tx.errors if e not in states]
        R.check(f"{name}: {tx.iface} without error frame", not bad,
                f"{len(bad)} error frames" + (f", first {bad[0][0]:#x} {bad[0][1].hex()}" if bad else "")
                + (f", {len(states)} state reports: " + " ".join(f"{d[1]:02x}/{d[6]}/{d[7]}" for _, d in states[:6]) if states else ""))
    return took


def blast(sock, stop, sent):
    seq = 0
    try:
        while not stop.is_set():
            push(sock, numbered(seq, 0))
            seq += 1
    finally:
        sent.append(seq)


def section_throughput(duts, seconds, minimum):
    print("== throughput: one channel sends as fast as the driver takes frames, the other one receives")
    for rate in (500000, 1000000):
        for tx, rx in (duts, duts[::-1]):
            name = f"throughput {rate} bit/s {tx}"
            try:
                configure(rx, rate)
                configure(tx, rate)
                sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
                sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER, None, 0)  # nothing to read
                sock.bind((tx,))
                sock.settimeout(0.1)
                before = counters(tx), counters(rx)
                stop, sent = threading.Event(), []
                thread = threading.Thread(target=blast, args=(sock, stop, sent))
                thread.start()
                try:
                    time.sleep(0.5)
                    t0, a0, b0 = time.monotonic(), counters(tx), counters(rx)
                    time.sleep(seconds)
                    t1, a1, b1 = time.monotonic(), counters(tx), counters(rx)
                finally:
                    stop.set()
                    thread.join(15)
                confirmed = (a1["tx_packets"] - a0["tx_packets"]) / (t1 - t0)
                received = (b1["rx_packets"] - b0["rx_packets"]) / (t1 - t0)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and counters(rx)["rx_packets"] - before[1]["rx_packets"] < sent[0]:
                    time.sleep(0.02)
                time.sleep(0.1)
                dtx, drx = delta(counters(tx), before[0]), delta(counters(rx), before[1])
                sock.close()
                R.check(f"{name}: at least {minimum[rate]} frames/s", confirmed >= minimum[rate],
                        f"{confirmed:.0f} frames/s confirmed, {received:.0f} frames/s received")
                R.check(f"{name}: every frame confirmed and received",
                        sent[0] == dtx["tx_packets"] == drx["rx_packets"],
                        f"sent {sent[0]}, confirmed {dtx['tx_packets']}, received {drx['rx_packets']}")
                clean = all(dtx[k] == 0 and drx[k] == 0 for k in COUNTERS if k not in ("tx_packets", "rx_packets"))
                R.check(f"{name}: nothing dropped, no error counted", clean and drx["tx_packets"] == 0, f"{tx} {dtx}, {rx} {drx}")
                healthy(name, (tx, rx))
            except Exception as exc:
                traceback.print_exc()
                R.check(f"{name}: ran", False, repr(exc))
            finally:
                down(tx)
                down(rx)


def section_order(duts, count, both):
    title = "both channels send at once" if both else "one channel sends, the other one receives"
    print(f"== order: {title}, {count} numbered frames per direction")
    for rate in (500000, 1000000):
        name = f"{'both' if both else 'order'} {rate} bit/s"
        a = b = None
        try:
            configure(duts[1], rate)
            configure(duts[0], rate)
            a, b = Stream(duts[0], 0), Stream(duts[1], 1)
            before = counters(duts[0]), counters(duts[1])
            if both:
                took = transfer(name, [(a, b), (b, a)], count, rate)
                print(f"        {2 * count / took:.0f} frames/s on the bus", flush=True)
            else:
                transfer(name, [(a, b)], count, rate)
                transfer(name, [(b, a)], count, rate)
            time.sleep(0.1)
            for iface, start in zip(duts, before):
                d = delta(counters(iface), start)
                clean = all(d[k] == 0 for k in COUNTERS if k not in ("tx_packets", "rx_packets"))
                R.check(f"{name}: {iface} counted {count} sent and {count} received, nothing dropped",
                        clean and d["tx_packets"] == count and d["rx_packets"] == count, str(d))
            healthy(name, duts)
        except Exception as exc:
            traceback.print_exc()
            R.check(f"{name}: ran", False, repr(exc))
        finally:
            for stream in (a, b):
                if stream:
                    stream.close()
            down(duts[0])
            down(duts[1])


def after_restart(name, tx, rx, rate, start, zero=True, recovering=False):
    """rx listens while start() brings tx back: nothing may arrive that was handed over before.
    The interface counters cover the time until the socket of tx exists. Then both talk."""
    a, b = None, Stream(rx, 1)
    try:
        before = counters(tx), counters(rx)
        start()
        a = Stream(tx, 0)
        time.sleep(1.0)
        dtx, drx = delta(counters(tx), before[0]), delta(counters(rx), before[1])
        R.check(f"{name}: no stale frame on the bus after the restart",
                b.rx_count == 0 and a.echo_count == 0 and drx["rx_packets"] == 0 and dtx["tx_packets"] == 0,
                f"{b.rx_count} frames received" + (f", {b.rx_bad[0]}" if b.rx_bad else "") + f", {a.echo_count} confirmed; "
                f"{rx} rx_packets +{drx['rx_packets']}, {tx} tx_packets +{dtx['tx_packets']}")
        a.close()
        b.close()
        a, b = Stream(tx, 0), Stream(rx, 1)
        transfer(f"{name}, after the restart", [(a, b), (b, a)], 200, rate, recovering)
        healthy(f"{name}, after the restart", (tx, rx), zero)
    finally:
        for stream in (a, b):
            if stream:
                stream.close()


def section_noack(duts, rate=500000):
    print("== no acknowledge: the frames stay open; the channel stop must empty the queue of the device")
    for tx, other in (duts, duts[::-1]):
        for n in (1, 2, 10, WINDOW, WINDOW + 8):
            name = f"no ack {tx} {n} frames"
            a = None
            try:
                down(other)
                configure(tx, rate)
                a = Stream(tx, 0)
                before = counters(tx)
                for _ in range(n):
                    push(a.sock, numbered(a.sent, 0))
                    a.sent += 1
                time.sleep(0.5)
                confirmed, st = a.echo_count, state(tx)
                ack_errors = sum(1 for can_id, _ in a.errors if can_id & CAN_ERR_ACK)
                a.close()
                a = None
                if not R.check(f"{name}: no frame acknowledged", confirmed == 0, f"{confirmed} confirmed"):
                    print("        another node acknowledges on this bus: section ended", flush=True)
                    return
                R.check(f"{name}: acknowledge errors reported, controller error-passive",
                        ack_errors > 0 and st == "ERROR-PASSIVE", f"{ack_errors} error frames with ACK, state {st}")
                down(tx)
                d = delta(counters(tx), before)
                R.check(f"{name}: open frames counted as dropped at the stop",
                        d["tx_packets"] == 0 and d["tx_dropped"] == min(n, WINDOW),
                        f"tx_packets +{d['tx_packets']}, tx_dropped +{d['tx_dropped']}")
                configure(other, rate)
                after_restart(name, tx, other, rate, lambda: configure(tx, rate))
            except Exception as exc:
                traceback.print_exc()
                R.check(f"{name}: ran", False, repr(exc))
            finally:
                if a:
                    a.close()
                down(tx)
                down(other)


def section_stop(duts, rate=500000, rounds=6):
    print("== stop under load: the interface goes down while it sends as fast as it can")
    for i in range(rounds):
        tx, rx = duts if i % 2 == 0 else duts[::-1]
        name = f"stop under load {tx} round {i + 1}"
        a = b = None
        try:
            configure(rx, rate)
            configure(tx, rate)
            a, b = Stream(tx, 0), Stream(rx, 1)
            before = counters(tx)
            thread = threading.Thread(target=a.send)
            thread.start()
            time.sleep(0.3 + 0.137 * i)
            down(tx)
            thread.join(15)
            time.sleep(0.3)
            sent, confirmed, received = a.sent, a.echo_count, b.rx_count
            d = delta(counters(tx), before)
            with open(f"/sys/class/net/{tx}/tx_queue_len") as f:
                qlen = int(f.read())
            R.check(f"{name}: sender ended with the interface", a.failure is None and not thread.is_alive(), repr(a.failure))
            R.check(f"{name}: frames up to the stop received and confirmed in order",
                    received > 0 and not b.rx_bad and not a.echo_bad and confirmed <= received <= sent,
                    f"sent {sent}, received {received}, confirmed {confirmed}"
                    + (f", {b.rx_bad[0]}" if b.rx_bad else "") + (f", {a.echo_bad[0]}" if a.echo_bad else ""))
            # tx_packets: receipts the driver took. The network core drops the echo of a receipt
            # that arrives after the interface left the running state, so fewer reach the socket.
            # tx_dropped: the open frames of the driver and the frames the sender handed over
            # while the interface went down. The rest was in the interface queue, which the
            # network core empties without a count. It holds tx_queue_len frames and one more:
            # a frame taken out while the driver stopped the queue goes back outside that limit.
            unconfirmed, queued = received - d["tx_packets"], sent - d["tx_packets"] - d["tx_dropped"]
            R.check(f"{name}: every sent frame confirmed, dropped or in the interface queue",
                    confirmed <= d["tx_packets"] and 0 <= unconfirmed <= WINDOW
                    and unconfirmed <= d["tx_dropped"] and 0 <= queued <= qlen + 1,
                    f"sent {sent}: tx_packets +{d['tx_packets']}, tx_dropped +{d['tx_dropped']}, {queued} in the queue of {qlen}; "
                    f"{unconfirmed} on the bus without receipt, {d['tx_packets'] - confirmed} echoes after the stop began")
            a.close()
            b.close()
            a = b = None
            after_restart(name, tx, rx, rate, lambda: configure(tx, rate), zero=False)
        except Exception as exc:
            traceback.print_exc()
            R.check(f"{name}: ran", False, repr(exc))
        finally:
            for stream in (a, b):
                if stream:
                    stream.close()
            down(tx)
            down(rx)


def section_busoff(duts, rounds=2):
    print("== bus-off with open frames: both channels send at once, one at a quarter of the bit rate")
    for i in range(rounds):
        fast, slow = duts if i % 2 == 0 else duts[::-1]
        name = f"bus-off round {i + 1}"
        a = b = None
        try:
            configure(slow, 125000)
            configure(fast, 500000)
            a, b = Stream(fast, 0), Stream(slow, 1)
            before = {fast: counters(fast), slow: counters(slow)}
            threads = [threading.Thread(target=s.send, daemon=True) for s in (a, b)]
            for thread in threads:
                thread.start()
            victim, deadline = None, time.monotonic() + 15
            while victim is None and time.monotonic() < deadline:
                time.sleep(0.05)
                for iface in (fast, slow):
                    if state(iface) == "BUS-OFF":
                        victim = iface
                        break
            if victim is None:
                a.halt.set()
                b.halt.set()
                for thread in threads:
                    thread.join(5)
                R.skip(name, f"no channel reached bus-off within 15 s (states {state(fast)}, {state(slow)})")
                continue
            other = slow if victim == fast else fast
            rate = 500000 if victim == fast else 125000
            stream = a if victim == fast else b
            a.halt.set()
            b.halt.set()
            for thread in threads:
                thread.join(5)
            down(other)
            time.sleep(0.3)
            flagged = any(can_id & CAN_ERR_BUSOFF for can_id, _ in stream.errors)
            d = delta(counters(victim), before[victim])
            R.check(f"{name}: {victim} reports bus-off", flagged and state(victim) == "BUS-OFF",
                    f"error frame with bus-off: {flagged}, state {state(victim)}, {len(stream.errors)} error frames")
            # As in the stop section: tx_dropped has the open frames and the frames the sender handed
            # over after bus-off; the interface queue held tx_queue_len frames and one more at most.
            with open(f"/sys/class/net/{victim}/tx_queue_len") as f:
                qlen = int(f.read())
            queued = stream.sent - d["tx_packets"] - d["tx_dropped"]
            R.check(f"{name}: every frame {victim} sent is confirmed, dropped or in the interface queue",
                    stream.echo_count == d["tx_packets"] and d["tx_dropped"] >= 1 and 0 <= queued <= qlen + 1,
                    f"sent {stream.sent}: tx_packets +{d['tx_packets']}, tx_dropped +{d['tx_dropped']}, "
                    f"{queued} in the queue of {qlen}")
            a.close()
            b.close()
            a = b = None
            configure(other, rate)
            after_restart(name, victim, other, rate, lambda: ip("link", "set", victim, "type", "can", "restart"), zero=False)
        except Exception as exc:
            traceback.print_exc()
            R.check(f"{name}: ran", False, repr(exc))
        finally:
            for stream in (a, b):
                if stream:
                    stream.close()
            down(fast)
            down(slow)


def wait_enter(seconds):
    """Wait for the Enter key. Without a terminal 20 s pass instead."""
    if not sys.stdin.isatty():
        time.sleep(min(seconds, 20))
        return False
    termios.tcflush(sys.stdin, termios.TCIFLUSH)
    ready, _, _ = select.select([sys.stdin], [], [], seconds)
    if ready:
        sys.stdin.readline()
    return bool(ready)


def section_check(duts, rate=500000, count=20):
    """A few frames in each direction: fails within seconds on a bus without traffic."""
    print("== bus check: both channels exchange a few frames")
    a = b = None
    good = False
    try:
        configure(duts[1], rate)
        configure(duts[0], rate)
        a, b = Stream(duts[0], 0), Stream(duts[1], 1)
        for tx, rx in ((a, b), (b, a)):
            for _ in range(count):
                push(tx.sock, numbered(tx.sent, tx.sender))
                tx.sent += 1
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and (rx.rx_count < count or tx.echo_count < count):
                time.sleep(0.02)
        good = (a.echo_count == b.rx_count == b.echo_count == a.rx_count == count
                and not a.errors and not b.errors and not a.rx_bad and not b.rx_bad)
        R.check("bus check: traffic in both directions, no error frame", good,
                f"{duts[0]}: {a.echo_count} confirmed, {a.rx_count} received, {len(a.errors)} error frames, state {state(duts[0])}; "
                f"{duts[1]}: {b.echo_count} confirmed, {b.rx_count} received, {len(b.errors)} error frames, state {state(duts[1])}")
    except Exception as exc:
        traceback.print_exc()
        R.check("bus check: ran", False, repr(exc))
    finally:
        for stream in (a, b):
            if stream:
                stream.close()
        down(duts[0])
        down(duts[1])
    return good


def section_short(duts, wait, victims, rate=500000):
    print("== bus-off by a short circuit: one channel sends at full rate, CAN-H is shorted to CAN-L by hand")
    for victim, other in (duts, duts[::-1]):
        if victim not in victims:
            continue
        name = f"short circuit {victim}"
        a = b = None
        try:
            configure(other, rate)
            configure(victim, rate)
            a, b = Stream(victim, 0), Stream(other, 1)
            b.tolerate_repeat = True
            before = counters(victim)
            thread = threading.Thread(target=a.send, daemon=True)
            thread.start()
            time.sleep(0.5)
            if not R.check(f"{name}: traffic before the short", a.echo_count > 0 and b.rx_count > 0 and not a.errors,
                           f"{a.echo_count} confirmed, {b.rx_count} received, {len(a.errors)} error frames"):
                print("        no clean traffic: is the bus still shorted? round ended", flush=True)
                a.halt.set()
                thread.join(15)
                continue
            print(f"\n>>> {name}: SHORT CAN-H TO CAN-L NOW (waits {wait:.0f} s for bus-off)", flush=True)
            flagged, off, seen, polls, deadline = False, False, 0, 0, time.monotonic() + wait
            while not flagged and not off and time.monotonic() < deadline and os.path.exists(f"/sys/class/net/{victim}"):
                time.sleep(0.02)
                n = len(a.errors)
                flagged = any(can_id & CAN_ERR_BUSOFF for can_id, _ in a.errors[seen:n])
                seen, polls = n, polls + 1
                if polls % 25 == 0:  # the state as well, should the error frame be missing
                    off = state(victim) == "BUS-OFF"
            a.halt.set()
            thread.join(15)
            if not os.path.exists(f"/sys/class/net/{victim}"):
                R.check(f"{name}: the device stays present", False, f"{victim} is gone: device fault, see the kernel log")
                print("        section ended", flush=True)
                return
            if not flagged and not off:
                R.skip(name, f"no bus-off within {wait:.0f} s (state {state(victim)}, {len(a.errors)} error frames)")
                continue
            time.sleep(0.3)
            flagged = any(can_id & CAN_ERR_BUSOFF for can_id, _ in a.errors)
            sent, confirmed, received = a.sent, a.echo_count, b.rx_count
            d = delta(counters(victim), before)
            with open(f"/sys/class/net/{victim}/tx_queue_len") as f:
                qlen = int(f.read())
            st, st_other = state(victim), state(other)
            R.check(f"{name}: {victim} reports bus-off, {other} does not",
                    flagged and st == "BUS-OFF" and st_other != "BUS-OFF",
                    f"error frame with bus-off: {flagged}, states {st} and {st_other}, "
                    f"{len(a.errors)} error frames on {victim}, {len(b.errors)} on {other}")
            R.check(f"{name}: sender ended", a.failure is None and not thread.is_alive(), repr(a.failure))
            R.check(f"{name}: frames up to the fault received and confirmed in order",
                    not b.rx_bad and not a.echo_bad and confirmed <= received <= sent,
                    f"sent {sent}, received {received}, confirmed {confirmed}, {b.rx_repeats} repeated on the bus"
                    + (f", {b.rx_bad[0]}" if b.rx_bad else "") + (f", {a.echo_bad[0]}" if a.echo_bad else ""))
            # As in the stop section: the open frames of the driver count in tx_dropped, with them the
            # frames the sender handed over after the interface lost its carrier; the interface queue
            # held tx_queue_len frames and one more at most.
            unconfirmed, queued = received - d["tx_packets"], sent - d["tx_packets"] - d["tx_dropped"]
            R.check(f"{name}: open frames dropped, every sent frame confirmed, dropped or in the interface queue",
                    confirmed == d["tx_packets"] and d["tx_dropped"] >= 1 and 0 <= unconfirmed <= WINDOW
                    and unconfirmed <= d["tx_dropped"] and 0 <= queued <= qlen + 1,
                    f"sent {sent}: tx_packets +{d['tx_packets']}, tx_dropped +{d['tx_dropped']}, {queued} in the queue of {qlen}; "
                    f"{unconfirmed} on the bus without receipt")
            print(f">>> {name}: bus-off reached. REMOVE THE SHORT, then press Enter (goes on after {wait:.0f} s)", flush=True)
            pressed = wait_enter(wait)
            print(f"        {'Enter pressed' if pressed else 'no Enter'}: going on", flush=True)
            time.sleep(1.0)
            R.check(f"{name}: {victim} stays bus-off without a restart request and sends nothing",
                    state(victim) == "BUS-OFF" and b.rx_count == received and a.echo_count == confirmed,
                    f"state {state(victim)}, {b.rx_count - received} frames received, {a.echo_count - confirmed} confirmed since bus-off")
            a.close()
            b.close()
            a = b = None
            after_restart(name, victim, other, rate, lambda: ip("link", "set", victim, "type", "can", "restart"),
                          zero=False, recovering=True)
            if state(victim) == "BUS-OFF":
                print("        bus-off again after the restart: the bus was still shorted, the round does not count", flush=True)
        except Exception as exc:
            traceback.print_exc()
            R.check(f"{name}: ran", False, repr(exc))
        finally:
            for stream in (a, b):
                if stream:
                    stream.close()
            for iface in (victim, other):
                try:
                    down(iface)
                except Exception:
                    pass


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dut", nargs=2, required=True, metavar="IFACE", help="both channels of the CANcase XL")
    parser.add_argument("--count", type=int, default=20000, help="frames per direction in the order sections")
    parser.add_argument("--seconds", type=float, default=5.0, help="duration of one throughput measurement")
    parser.add_argument("--min-500k", type=int, default=3300, help="required frames/s at 500 kbit/s")
    parser.add_argument("--min-1m", type=int, default=5500, help="required frames/s at 1 Mbit/s")
    parser.add_argument("--only", default="throughput,order,both,noack,stop", help="comma list of sections")
    parser.add_argument("--short-wait", type=float, default=120.0, help="seconds to wait for the short circuit and for Enter")
    parser.add_argument("--short-victim", metavar="IFACE", help="section short: only the round in which this channel sends")
    args = parser.parse_args()
    if os.geteuid():
        sys.exit("run as root: the script configures the interfaces")
    sections = set(args.only.split(","))
    try:
        for iface in args.dut:
            down(iface)
        if "check" in sections and not section_check(args.dut):
            print("bus check failed: the other sections are left out")
            sections = set()
        if "throughput" in sections:
            section_throughput(args.dut, args.seconds, {500000: args.min_500k, 1000000: args.min_1m})
        if "order" in sections:
            section_order(args.dut, args.count, False)
        if "both" in sections:
            section_order(args.dut, args.count, True)
        if "noack" in sections:
            section_noack(args.dut)
        if "stop" in sections:
            section_stop(args.dut)
        if "busoff" in sections:
            section_busoff(args.dut)
        if "short" in sections:
            section_short(args.dut, args.short_wait, [args.short_victim] if args.short_victim else args.dut)
    finally:
        for iface in args.dut:
            try:
                down(iface)
            except Exception:
                pass
    print(f"\n{R.count} checks, {len(R.failed)} failed, {len(R.skipped)} skipped")
    for name in R.failed:
        print(f"  FAILED: {name}")
    sys.exit(1 if R.failed else 0)


if __name__ == "__main__":
    main()
