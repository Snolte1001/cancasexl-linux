#!/usr/bin/env python3
"""Hardware test for the channel restart and the device recovery (driver 0.2.2).

Run as root:
    recovery_test.py --dut can123456_1 can123456_2

Both channels of the CANcase XL share one terminated bus. No other node may acknowledge on it:
other adapters are disconnected or their interfaces are DOWN. The script sends on the bus at
500 kbit/s, resets the device on USB, unbinds and binds the driver and leaves the interfaces
DOWN. Other CANcase XL devices must be unplugged.

    --only LIST   comma list of the sections below (default: all)

    check      a short exchange between both channels; when it fails the other sections are left out
    receipt    one receipt is dropped: after a single frame the channel restarts at the receipt
               deadline, in a stream at the next receipt
    limit      every receipt is dropped: three restarts, then the channel stays stopped until down/up
    fault      device fault under traffic: recovery without a USB reset
    reload     the same and the way without a USB reset fails: USB reset by the driver, firmware
               loaded again
    usbreset   USB reset from outside under traffic: the driver stays bound and loads the firmware
               again
    attempts   three recoveries within a minute, the fourth fault leaves the device faulted; unbind
               and bind bring it back
    giveup     every recovery attempt fails: faulted after three attempts; unbind and bind bring the
               device back
    unplug     not in the default list, needs a person: both channels send to each other, the
               script asks to unplug the device and to plug it into the same port again

    --unplug-wait S  seconds the section unplug waits for each of the two steps (default 300)

usbreset and unplug run with every build. The other sections provoke their fault through the module
parameter test_fault, which only a module built with `make XL_TEST=1` has; without it they are
skipped.
"""
import argparse
import os
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bittiming_listen_test import R, configure, down  # noqa: E402
from device_test import LOADED, Device, ifindex, is_up, restarts  # noqa: E402
from tx_window_test import (WINDOW, Stream, counters, delta, healthy, numbered, push, section_check,  # noqa: E402
                            state, transfer)

PARAM = "/sys/module/cancasexl/parameters/test_fault"
RATE = 500000
CAN_ERR_TX_TIMEOUT, CAN_ERR_RESTARTED = 0x001, 0x100
GIVEN_UP = "3 recovery attempts within 60 s are used up; replug required"
FAULT = "transport/protocol fault"


def inject(code):
    with open(PARAM, "w") as f:
        f.write(str(code))


def taken(timeout=2.0):
    """True once the driver has taken the written code."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with open(PARAM) as f:
            if int(f.read()) == 0:
                return True
        time.sleep(0.02)
    return False


def forget_attempts():
    """Recoveries of the sections before do not count against the three attempts of a minute."""
    if os.path.exists(PARAM):
        inject(60)
        if not taken():
            raise RuntimeError("the driver did not take test_fault=60")


def wait_for(condition, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


def flags(stream):
    return [can_id for can_id, _ in stream.errors]


def text(ids):
    return " ".join(f"{can_id:#x}" for can_id in ids) or "none"


def close(*streams):
    for stream in streams:
        if stream:
            stream.close()


def works(name, dev):
    """New sockets: 200 frames in each direction, both controllers error-active afterwards."""
    a = b = None
    try:
        configure(dev.duts[1], RATE)
        configure(dev.duts[0], RATE)
        a, b = Stream(dev.duts[0], 0), Stream(dev.duts[1], 1)
        transfer(name, [(a, b), (b, a)], 200, RATE)
        healthy(name, dev.duts, zero=False)
    finally:
        close(a, b)
        for iface in dev.duts:
            down(iface)


def usable(dev):
    try:
        for iface in dev.duts:
            configure(iface, RATE)
            down(iface)
        return True
    except (RuntimeError, OSError):
        return False


def rebind(dev, name):
    """The way out of the faulted state without unplugging."""
    dev.mark()
    R.check(f"{name}: unbind of the faulted device accepted", dev.bind("unbind"))
    R.check(f"{name}: bind accepted", dev.bind())
    R.check(f"{name}: interfaces after the bind", dev.wait(True, 15))
    dev.show()
    works(f"{name}, after unbind and bind", dev)


def section_receipt(dev):
    print("== receipt: one receipt is dropped; the channel restarts, the sockets stay")
    for i, victim in enumerate(dev.duts):
        other = dev.duts[1 - i]
        name = f"receipt {victim}"
        a = b = None
        try:
            configure(other, RATE)
            configure(victim, RATE)
            a, b = Stream(victim, 0), Stream(other, 1)
            transfer(f"{name}, before", [(a, b)], 100, RATE)

            # A single frame: no receipt follows that could show the gap. The deadline of 5 s does.
            before, count = counters(victim), restarts(victim)
            received, confirmed = b.rx_count, a.echo_count
            dev.mark()
            inject(11 + i)
            started = time.monotonic()
            push(a.sock, numbered(a.sent, a.sender))
            a.sent += 1
            came = wait_for(lambda: any(f & CAN_ERR_RESTARTED for f in flags(a)), 9)
            took = time.monotonic() - started
            time.sleep(0.3)
            d = delta(counters(victim), before)
            R.check(f"{name}, single frame: restart at the receipt deadline of 5 s", came and 4.5 <= took <= 6.5, f"{took:.1f} s")
            R.check(f"{name}, single frame: one error frame, restarted with transmit timeout",
                    flags(a) == [CAN_ERR_RESTARTED | CAN_ERR_TX_TIMEOUT], text(flags(a)))
            R.check(f"{name}, single frame: on the bus, not confirmed, counted as dropped",
                    b.rx_count == received + 1 and a.echo_count == confirmed and d["tx_dropped"] == 1 and d["tx_packets"] == 0,
                    f"{b.rx_count - received} received, {a.echo_count - confirmed} confirmed, "
                    f"tx_packets +{d['tx_packets']}, tx_dropped +{d['tx_dropped']}")
            R.check(f"{name}, single frame: restart counted, channel error-active",
                    restarts(victim) == count + 1 and state(victim) == "ERROR-ACTIVE",
                    f"restarts +{restarts(victim) - count}, state {state(victim)}")
            line = f"channel {i + 1} restarted: TX receipt timeout (restart 1 of 3 without a receipt)"
            R.check(f"{name}, single frame: restart in the kernel log", dev.logged(line) == 1, f"{dev.logged(line)} lines")
            a.errors.clear()
            a.echo_next = a.sent  # the frame without receipt is not confirmed any more
            transfer(f"{name}, same sockets after the restart", [(a, b), (b, a)], 200, RATE)

            # A stream: the receipt after the dropped one does not fit the oldest open frame.
            before, count = counters(victim), restarts(victim)
            sent, received = a.sent, b.rx_count
            a.errors.clear()
            thread = threading.Thread(target=a.send, daemon=True)
            thread.start()
            time.sleep(0.5)
            dev.mark()
            inject(11 + i)
            started = time.monotonic()
            came = wait_for(lambda: any(f & CAN_ERR_RESTARTED for f in flags(a)), 4)
            took = time.monotonic() - started
            confirmed = a.echo_count
            time.sleep(1.0)
            went_on = a.echo_count - confirmed
            a.halt.set()
            thread.join(15)
            time.sleep(0.5)
            dev.show()
            d = delta(counters(victim), before)
            sent, received = a.sent - sent, b.rx_count - received
            R.check(f"{name}, stream: restart at the next receipt", came and took < 1.0, f"{took * 1000:.0f} ms")
            R.check(f"{name}, stream: one error frame, restarted without transmit timeout",
                    flags(a) == [CAN_ERR_RESTARTED], text(flags(a)))
            rejected = dev.logged(f"TX receipt rejected: channel={i + 1}")
            line = f"channel {i + 1} restarted: TX receipt rejected (restart 1 of 3 without a receipt)"
            R.check(f"{name}, stream: one rejected receipt and one restart in the kernel log",
                    rejected == 1 and dev.logged(line) == 1, f"{rejected} rejected, {dev.logged(line)} restarts")
            R.check(f"{name}, stream: restart counted, channel error-active",
                    restarts(victim) == count + 1 and state(victim) == "ERROR-ACTIVE",
                    f"restarts +{restarts(victim) - count}, state {state(victim)}")
            R.check(f"{name}, stream: the sender goes on with the same socket",
                    went_on > 0 and a.failure is None and not thread.is_alive(), f"{went_on} confirmed in 1 s, {a.failure!r}")
            # The open frames end as dropped. Those of them that were on the bus reached the other channel.
            R.check(f"{name}, stream: every sent frame confirmed or dropped",
                    sent == d["tx_packets"] + d["tx_dropped"] and 1 <= d["tx_dropped"] <= WINDOW + 1
                    and d["tx_packets"] <= received <= sent,
                    f"sent {sent}, received {received}, tx_packets +{d['tx_packets']}, tx_dropped +{d['tx_dropped']}")
            R.check(f"{name}, stream: one gap in the confirmed frames, one at most in the received ones",
                    len(a.echo_bad) == 1 and len(b.rx_bad) <= 1,
                    f"confirmed: {a.echo_bad[:2]}, received: {b.rx_bad[:2]}")
            close(a, b)
            a = b = None
            works(f"{name}, new sockets", dev)
        except Exception as exc:
            traceback.print_exc()
            R.check(f"{name}: ran", False, repr(exc))
        finally:
            close(a, b)
            inject(0)
            dev.all_down()


def section_limit(dev):
    print("== limit: every receipt is dropped; after three restarts the channel stays stopped until down/up")
    for i, victim in enumerate(dev.duts):
        other = dev.duts[1 - i]
        name = f"limit {victim}"
        a = b = None
        try:
            configure(other, RATE)
            configure(victim, RATE)
            a, b = Stream(victim, 0), Stream(other, 1)
            transfer(f"{name}, before", [(a, b)], 100, RATE)
            before, count = counters(victim), restarts(victim)
            received, confirmed = b.rx_count, a.echo_count
            dev.mark()
            inject(21 + i)
            started = time.monotonic()
            thread = threading.Thread(target=a.send, daemon=True)
            thread.start()
            stopped = dev.wait_log(f"channel {i + 1} stopped: TX receipt timeout; down/up required", 35)
            took = time.monotonic() - started
            inject(0)
            a.halt.set()
            thread.join(15)
            time.sleep(0.5)
            dev.show()
            d = delta(counters(victim), before)
            received = b.rx_count - received
            R.check(f"{name}: channel stopped when the fourth restart was due", stopped and 19 <= took <= 23, f"{took:.1f} s")
            lines = [dev.logged(f"channel {i + 1} restarted: TX receipt timeout (restart {k} of 3 without a receipt)")
                     for k in (1, 2, 3)]
            R.check(f"{name}: three restarts in the kernel log", lines == [1, 1, 1], str(lines))
            R.check(f"{name}: three error frames, restarted with transmit timeout",
                    flags(a) == [CAN_ERR_RESTARTED | CAN_ERR_TX_TIMEOUT] * 3, text(flags(a)))
            R.check(f"{name}: restarts counted, channel stopped, the other channel error-active",
                    restarts(victim) == count + 3 and state(victim) == "STOPPED" and state(other) == "ERROR-ACTIVE",
                    f"restarts +{restarts(victim) - count}, states {state(victim)} and {state(other)}")
            R.check(f"{name}: sender ended", a.failure is None and not thread.is_alive(), repr(a.failure))
            # Four times a full window went onto the bus; no frame of it was confirmed.
            R.check(f"{name}: no frame confirmed, four windows on the bus in order, all counted as dropped",
                    a.echo_count == confirmed and d["tx_packets"] == 0 and received == 4 * WINDOW and not b.rx_bad
                    and d["tx_dropped"] >= received,
                    f"{a.echo_count - confirmed} confirmed, {received} received, tx_packets +{d['tx_packets']}, "
                    f"tx_dropped +{d['tx_dropped']}" + (f", {b.rx_bad[0]}" if b.rx_bad else ""))
            close(a, b)
            a = b = None
            works(f"{name}, after down/up", dev)
        except Exception as exc:
            traceback.print_exc()
            R.check(f"{name}: ran", False, repr(exc))
        finally:
            close(a, b)
            inject(0)
            dev.all_down()


def recovery_under_traffic(name, dev, trigger, expected, absent):
    """Both channels send to each other at full rate, trigger() faults the device.
    expected: (text in the kernel log, number of lines); absent: texts that must not appear."""
    duts = dev.duts
    a = b = None
    try:
        forget_attempts()
        configure(duts[1], RATE)
        configure(duts[0], RATE)
        index = [ifindex(d) for d in duts]
        before = [counters(d) for d in duts]
        count = [restarts(d) for d in duts]
        a, b = Stream(duts[0], 0), Stream(duts[1], 1)
        streams = (a, b)
        threads = [threading.Thread(target=s.send, daemon=True) for s in streams]
        for thread in threads:
            thread.start()
        time.sleep(1.0)
        R.check(f"{name}: traffic in both directions before the fault",
                all(s.echo_count and s.rx_count and not s.errors and not s.echo_bad and not s.rx_bad for s in streams),
                "; ".join(f"{s.iface}: {s.echo_count} confirmed, {s.rx_count} received, {len(s.errors)} error frames" for s in streams))
        dev.mark()
        started = time.monotonic()
        trigger()
        recovered = dev.wait_log("device recovered", 30)
        took = time.monotonic() - started
        mid = [(s.echo_count, s.rx_count) for s in streams]
        time.sleep(1.5)
        went_on = [(s.echo_count - e, s.rx_count - r) for s, (e, r) in zip(streams, mid)]
        for s in streams:
            s.halt.set()
        for thread in threads:
            thread.join(15)
        time.sleep(0.5)
        dev.show()
        R.check(f"{name}: device recovered", recovered, f"{took:.1f} s after the fault")
        for line, n in expected:
            R.check(f"{name}: kernel log: {n} x '{line}'", dev.logged(line) == n, f"{dev.logged(line)} lines")
        for line in absent:
            R.check(f"{name}: kernel log: no '{line}'", dev.logged(line) == 0, f"{dev.logged(line)} lines")
        R.check(f"{name}: the interfaces stay registered and UP",
                dev.present() and [ifindex(d) for d in duts] == index and all(is_up(d) for d in duts))
        for s, d0, c0, (echoes, frames), thread in zip(streams, before, count, went_on, threads):
            label = f"{name}: {s.iface}"
            R.check(f"{label}: one error frame, restarted", flags(s) == [CAN_ERR_RESTARTED], text(flags(s)))
            R.check(f"{label}: restart counted, error-active",
                    restarts(s.iface) == c0 + 1 and state(s.iface) == "ERROR-ACTIVE",
                    f"restarts +{restarts(s.iface) - c0}, state {state(s.iface)}")
            R.check(f"{label}: traffic goes on with the same socket",
                    echoes > 0 and frames > 0 and s.failure is None and not thread.is_alive(),
                    f"{echoes} confirmed and {frames} received in 1.5 s, {s.failure!r}")
            R.check(f"{label}: one gap at most in the confirmed and in the received frames",
                    len(s.echo_bad) <= 1 and len(s.rx_bad) <= 1, f"confirmed: {s.echo_bad[:2]}, received: {s.rx_bad[:2]}")
            # Frames handed over while the interface was detached are lost; the numbers are reported.
            d = delta(counters(s.iface), d0)
            R.check(f"{label}: confirmed frames match the counter, open frames counted as dropped",
                    s.echo_count == d["tx_packets"] and d["tx_dropped"] >= 1,
                    f"sent {s.sent}, confirmed {s.echo_count}, tx_packets +{d['tx_packets']}, tx_dropped +{d['tx_dropped']}, "
                    f"{s.sent - d['tx_packets'] - d['tx_dropped']} lost without a count")
        close(a, b)
        a = b = None
        works(f"{name}, new sockets", dev)
    except Exception as exc:
        traceback.print_exc()
        R.check(f"{name}: ran", False, repr(exc))
    finally:
        close(a, b)
        dev.all_down()


STARTED = [("channel 1 started again", 1), ("channel 2 started again", 1)]


def section_fault(dev):
    print("== fault: device fault under traffic; recovery without a USB reset")
    recovery_under_traffic("fault", dev, lambda: inject(50),
                           [(FAULT + " -5", 1), ("recovery attempt 1 of 3", 1)] + STARTED,
                           ["recovery: USB reset", LOADED, "USB reset from outside", " failed"])


def section_reload(dev):
    print("== reload: device fault under traffic, the way without a USB reset fails; USB reset by the driver")
    recovery_under_traffic("reload", dev, lambda: inject(51),
                           [(FAULT + " -5", 1), ("recovery attempt 1 of 3", 1), ("recovery without a USB reset failed", 1),
                            ("recovery: USB reset", 1), (LOADED, 1)] + STARTED,
                           ["USB reset from outside", "recovery attempt 1 failed"])


def section_usbreset(dev):
    print("== usbreset: USB reset from outside under traffic; the driver stays bound and loads the firmware again")
    recovery_under_traffic("usbreset", dev, dev.reset,
                           [("USB reset from outside", 1), (FAULT + " -104", 1), ("recovery attempt 1 of 3", 1), (LOADED, 1)]
                           + STARTED,
                           ["recovery: USB reset", " failed"])


def section_attempts(dev):
    print("== attempts: three recoveries within a minute; the fourth fault leaves the device faulted")
    forget_attempts()
    for iface in dev.duts:
        configure(iface, RATE)
    for k in (1, 2, 3):
        dev.mark()
        inject(50)
        recovered = dev.wait_log("device recovered", 15)
        R.check(f"attempts: fault {k} recovered as attempt {k} of 3",
                recovered and dev.logged(f"recovery attempt {k} of 3") == 1 and dev.matched(r"recovery attempt \d+ of") == 1)
        time.sleep(0.3)
    a = b = None
    try:
        a, b = Stream(dev.duts[0], 0), Stream(dev.duts[1], 1)
        transfer("attempts, after three recoveries", [(a, b), (b, a)], 100, RATE)
    finally:
        close(a, b)
    dev.mark()
    inject(50)
    given_up = dev.wait_log(GIVEN_UP, 15)
    dev.show()
    R.check("attempts: the fourth fault within the minute is not recovered",
            given_up and dev.matched(r"recovery attempt \d+ of") == 0 and dev.logged("device recovered") == 0)
    R.check("attempts: the interfaces stay registered", dev.present())
    rebind(dev, "attempts")


def section_giveup(dev):
    print("== giveup: every recovery attempt fails; the device stays faulted until unbind and bind")
    forget_attempts()
    for iface in dev.duts:
        configure(iface, RATE)
    dev.mark()
    started = time.monotonic()
    inject(52)
    given_up = dev.wait_log(GIVEN_UP, 30)
    took = time.monotonic() - started
    dev.show()
    failed = [dev.logged(f"recovery attempt {k} failed: -5") for k in (1, 2, 3)]
    R.check("giveup: three failed attempts, then the device stays faulted",
            given_up and failed == [1, 1, 1] and dev.logged("device recovered") == 0, f"failed attempts {failed}, {took:.1f} s")
    R.check("giveup: the interfaces stay registered", dev.present())
    rebind(dev, "giveup")


def section_unplug(dev, wait):
    print("== unplug: the device is unplugged under traffic and plugged in again")
    name, duts = "unplug", dev.duts
    a = b = None
    try:
        configure(duts[1], RATE)
        configure(duts[0], RATE)
        a, b = Stream(duts[0], 0), Stream(duts[1], 1)
        streams = (a, b)
        threads = [threading.Thread(target=s.send, daemon=True) for s in streams]
        for thread in threads:
            thread.start()
        time.sleep(1.0)
        clean = R.check(f"{name}: traffic in both directions before",
                        all(s.echo_count and s.rx_count and not s.errors and not s.echo_bad and not s.rx_bad for s in streams),
                        "; ".join(f"{s.iface}: {s.echo_count} confirmed, {s.rx_count} received, {len(s.errors)} error frames"
                                  for s in streams))
        gone = False
        if clean:
            dev.mark()
            print(f"\n>>> {name}: UNPLUG THE CANCASE XL FROM USB NOW (waits {wait:.0f} s)\n", flush=True)
            gone = dev.wait(False, wait)
        for s in streams:
            s.halt.set()
        for thread in threads:
            thread.join(15)
        if not clean or not R.check(f"{name}: interfaces removed after unplugging", gone):
            return
        time.sleep(1.0)
        dev.show()
        R.check(f"{name}: both senders ended", not any(thread.is_alive() for thread in threads),
                "; ".join(f"{s.iface}: sent {s.sent}, confirmed {s.echo_count}, {s.failure!r}" for s in streams))
        # The transfers fail before the hub reports the unplugging: one attempt may begin and fail.
        attempts = dev.matched(r"recovery attempt \d+ of")
        R.check(f"{name}: no recovery of the unplugged device, no channel stop sent to it",
                dev.logged("device recovered") == 0 and dev.logged(GIVEN_UP) == 0 and attempts <= 1
                and dev.logged("hardware stop failed") == 0,
                f"{dev.logged(FAULT)} fault lines, {attempts} recovery attempts, {dev.matched(r'recovery attempt [0-9]+ failed')} failed")
        close(a, b)
        a = b = None
        dev.mark()
        print(f"\n>>> {name}: PLUG THE CANCASE XL INTO THE SAME USB PORT NOW (waits {wait:.0f} s)\n", flush=True)
        deadline = time.monotonic() + wait
        while not os.path.isdir(dev.usb) and not dev.present() and time.monotonic() < deadline:
            time.sleep(0.1)
        seen = time.monotonic()
        if not R.check(f"{name}: interfaces after plugging in", dev.wait(True, 30), f"{time.monotonic() - seen:.1f} s after enumeration"):
            return
        dev.show()
        R.check(f"{name}: firmware loaded by the module, interfaces DOWN",
                dev.logged(LOADED) == 1 and not any(is_up(d) for d in duts), f"{dev.logged(LOADED)} downloads")
        works(f"{name}, after plugging in", dev)
    except Exception as exc:
        traceback.print_exc()
        R.check(f"{name}: ran", False, repr(exc))
    finally:
        close(a, b)
        dev.all_down()


SECTIONS = dict(receipt=section_receipt, limit=section_limit, fault=section_fault, reload=section_reload,
                usbreset=section_usbreset, attempts=section_attempts, giveup=section_giveup)
BY_HAND = ("unplug",)  # only with --only


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dut", nargs=2, required=True, metavar="IFACE", help="both channels of the CANcase XL")
    parser.add_argument("--only", default="check," + ",".join(SECTIONS), help="comma list of sections")
    parser.add_argument("--unplug-wait", type=float, default=300.0, help="seconds the section unplug waits for each step")
    args = parser.parse_args()
    if os.geteuid():
        sys.exit("run as root: the script configures the interfaces and resets the device")
    wanted = args.only.split(",")
    unknown = [name for name in wanted if name != "check" and name not in SECTIONS and name not in BY_HAND]
    if unknown:
        sys.exit(f"unknown section: {', '.join(unknown)}")
    dev = Device(args.dut, None, None)
    test_build = os.path.exists(PARAM)
    try:
        dev.all_down()
        if "check" in wanted and not section_check(args.dut):
            print("bus check failed: the other sections are left out")
            wanted = []
        for name in wanted:
            if name == "check":
                continue
            if name not in ("usbreset",) + BY_HAND and not test_build:
                R.skip(name, "the loaded module has no parameter test_fault (make XL_TEST=1)")
                continue
            if not usable(dev):
                # A section before left the device faulted.
                R.check(f"{name}: device usable at the start", False, "trying unbind and bind")
                dev.bind("unbind")
                dev.bind()
                dev.wait(True, 15)
                if not usable(dev):
                    print("the device is not usable: the other sections are left out")
                    break
            try:
                if name == "unplug":
                    section_unplug(dev, args.unplug_wait)
                else:
                    SECTIONS[name](dev)
            except Exception:
                traceback.print_exc()
                R.check(f"section {name} completed", False, "exception")
            dev.all_down()
    finally:
        if test_build:
            inject(0)
        dev.all_down()
    print(f"\n{R.count} checks, {len(R.failed)} failed, {len(R.skipped)} skipped")
    for name in R.failed:
        print(f"  FAILED: {name}")
    sys.exit(1 if R.failed else 0)


if __name__ == "__main__":
    main()
