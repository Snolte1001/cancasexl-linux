"""USB capture of a CANcaseXL under Windows with logged XL API steps.

Starts USBPcapCMD for the CANcaseXL only, runs a sequence through the Vector XL
API and writes a step log with wall-clock times next to the pcap file. The
times match each XL call to the USB traffic. Development tool: needs the
Vector driver, USBPcap, python-can and a console with administrator rights
(USBPcap). Captures are written to captures/, which is not part of the
repository.

    python xl_capture.py list
    python xl_capture.py flush [--serial N] [--count 10] [--bitrate 500000]
    python xl_capture.py flush --no-capture --hw-type 1
    python xl_capture.py dump CAPTURE.pcap [--ep 0x01,0x81] [--bytes 32] [--events]

flush: both channels of the device on one bus, no other node acknowledges.
Channel 1 sends COUNT frames that stay unacknowledged, then
 1. xlCanFlushTransmitQueue, channel 2 starts and acknowledges, 3 new frames;
 2. xlDeactivateChannel and xlActivateChannel instead of the flush;
 3. neither: channel 2 starts, all frames must arrive.
The step log shows which frames reached channel 2 in each part. The last form
runs the sequence on the virtual channels of the driver, without capture and
without a device, as a check of the script.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import re
import struct
import subprocess
import sys
import time
from pathlib import Path

USBPCAP = r"C:\Program Files\USBPcap\USBPcapCMD.exe"
CAPTURES = Path(__file__).resolve().parent.parent / "captures"
HWTYPE_CANCASEXL = 21
GAP = 0.4  # pause between steps, keeps them apart in the capture
TRANSFER = {0: "iso", 1: "int", 2: "ctl", 3: "blk"}


def usbpcap_devices() -> list[tuple[str, str, str]]:
    """(interface, address, description) of every device USBPcap lists."""
    found = []
    out = subprocess.run([USBPCAP, "--extcap-interfaces"], capture_output=True, text=True).stdout
    for iface in re.findall(r"\{value=([^}]+)\}", out):
        cfg = subprocess.run([USBPCAP, "--extcap-interface", iface, "--extcap-config"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
        for value, display in re.findall(r"\{arg=99\}\{value=(\d+)\}\{display=\[\d+\] ([^}]+)\}", cfg):
            found.append((iface, value, display))
    return found


def find_device(name: str) -> tuple[str, str]:
    devices = usbpcap_devices()
    for iface, address, display in devices:
        if name.lower() in display.lower():
            return iface, address
    for iface, address, display in devices:
        print(f"  {iface} [{address}] {display}")
    raise SystemExit(f"USBPcap lists no device with '{name}' in its description (see --usb-name)")


class Log:
    def __init__(self, path: Path | None):
        self.path = path
        self.steps: list[dict] = []

    def step(self, name: str, fn=None, **info):
        t0 = time.time_ns()
        entry = {"name": name, "t0_ns": t0, **info}
        try:
            result = fn() if fn else None
            if result is not None:
                entry["result"] = result
        except Exception as exc:
            entry["error"] = repr(exc)
            raise
        finally:
            entry["t1_ns"] = time.time_ns()
            self.steps.append(entry)
            shown = entry.get("error") or entry.get("result", "")
            if isinstance(shown, dict) and "summary" in shown:
                shown = shown["summary"]
            shown = str(shown)
            print(f"{(t0 - self.steps[0]['t0_ns']) / 1e9:8.3f}s {name} {shown[:600]}", flush=True)
            self.save()
            time.sleep(GAP)

    def save(self):
        if self.path:
            self.path.write_text(json.dumps(self.steps, indent=1), encoding="utf-8")


def xl():
    from can.interfaces.vector import xlclass, xldefine, xldriver
    return xldriver, xlclass, xldefine


def channels() -> list[dict]:
    xld, xlc, _ = xl()
    cfg = xlc.XLdriverConfig()
    xld.xlGetDriverConfig(cfg)
    result = []
    for i in range(cfg.channelCount):
        ch = cfg.channel[i]
        result.append({
            "name": ch.name.decode(errors="replace"), "hwType": ch.hwType, "hwIndex": ch.hwIndex,
            "hwChannel": ch.hwChannel, "serial": ch.serialNumber, "index": ch.channelIndex,
            "mask": ch.channelMask, "transceiver": ch.transceiverName.decode(errors="replace"),
            "isOnBus": ch.isOnBus,
        })
    return result


class Session:
    """One port on both CAN channels of the CANcaseXL."""

    def __init__(self, log: Log, serial: int, hw_type: int):
        self.xld, self.xlc, self.xdef = xl()
        self.log = log
        self.port = self.xlc.XLportHandle(-1)
        self.index: dict[int, str] = {}
        log.step("xlOpenDriver", lambda: self.xld.xlOpenDriver())

        def get_config():
            found = [c for c in channels() if c["hwType"] == hw_type and (not serial or c["serial"] == serial)]
            found.sort(key=lambda c: c["hwChannel"])
            if len(found) != 2:
                raise SystemExit(f"expected two channels of hardware type {hw_type}, found {found}")
            self.a, self.b = found[0]["mask"], found[1]["mask"]
            self.index = {found[0]["index"]: "ch1", found[1]["index"]: "ch2"}
            return found

        log.step("xlGetDriverConfig", get_config)
        self.all = self.a | self.b

        def open_port():
            perm = self.xlc.XLaccess(self.all)
            self.xld.xlOpenPort(self.port, b"cancasexl-cap", self.xlc.XLaccess(self.all), perm, 32768,
                                self.xdef.XL_InterfaceVersion.XL_INTERFACE_VERSION, self.xdef.XL_BusTypes.XL_BUS_TYPE_CAN)
            if perm.value != self.all:
                raise SystemExit("no init access to both channels (another program has them open)")
            return {"permission": perm.value}

        log.step("xlOpenPort", open_port, masks=self.all)

    def name(self, mask: int) -> str:
        return {self.a: "ch1", self.b: "ch2", self.all: "ch1+ch2"}[mask]

    def output_normal(self, mask: int):
        self.log.step(f"xlCanSetChannelOutput(normal) {self.name(mask)}", lambda: self.xld.xlCanSetChannelOutput(
            self.port, mask, self.xdef.XL_OutputMode.XL_OUTPUT_MODE_NORMAL))

    def bitrate(self, mask: int, rate: int):
        self.log.step(f"xlCanSetChannelBitrate({rate}) {self.name(mask)}",
                      lambda: self.xld.xlCanSetChannelBitrate(self.port, mask, rate))

    def activate(self, mask: int):
        self.log.step(f"xlActivateChannel {self.name(mask)}", lambda: self.xld.xlActivateChannel(
            self.port, mask, self.xdef.XL_BusTypes.XL_BUS_TYPE_CAN, self.xdef.XL_AC_Flags.XL_ACTIVATE_NONE))

    def deactivate(self, mask: int):
        self.log.step(f"xlDeactivateChannel {self.name(mask)}", lambda: self.xld.xlDeactivateChannel(self.port, mask))

    def flush(self, mask: int):
        self.log.step(f"xlCanFlushTransmitQueue {self.name(mask)}",
                      lambda: self.xld.xlCanFlushTransmitQueue(self.port, mask))

    def chip_state(self, mask: int):
        self.log.step(f"xlCanRequestChipState {self.name(mask)}",
                      lambda: self.xld.xlCanRequestChipState(self.port, mask))

    def send(self, mask: int, first_id: int, count: int):
        arr = (self.xlc.XLevent * count)()
        for i, ev in enumerate(arr):
            ev.tag = 10
            m = ev.tagData.msg
            m.id = first_id + i
            m.dlc = 8
            for j, value in enumerate(struct.pack("<II", i, first_id)):
                m.data[j] = value
        n = ctypes.c_uint(count)

        def call():
            self.xld.xlCanTransmit(self.port, mask, n, arr)
            return {"accepted": n.value}

        self.log.step(f"xlCanTransmit {count} frames 0x{first_id:03x}.. {self.name(mask)}", call)

    def receive(self, seconds: float, name: str):
        """Read the events of both channels. Frames are counted by channel, direction and ID."""
        def call():
            end = time.monotonic() + seconds
            frames: dict[str, list[int]] = {}
            other: dict[str, int] = {}
            raw: list[dict] = []
            while time.monotonic() < end:
                ev = self.xlc.XLevent()
                n = ctypes.c_uint(1)
                try:
                    self.xld.xlReceive(self.port, n, ev)
                except Exception:
                    time.sleep(0.005)
                    continue
                ch = self.index.get(ev.chanIndex, f"index{ev.chanIndex}")
                entry = {"tag": ev.tag, "ch": ch, "ts": ev.timeStamp}
                if ev.tag == 1:
                    m = ev.tagData.msg
                    entry.update(id=m.id, flags=m.flags, dlc=m.dlc)
                    if m.flags & 0x01:
                        key = f"{ch} error frame"
                        other[key] = other.get(key, 0) + 1
                    else:
                        kind = "sent" if m.flags & 0x40 else "tx request" if m.flags & 0x80 else "received"
                        frames.setdefault(f"{ch} {kind}", []).append(m.id)
                elif ev.tag == 4:
                    s = ev.tagData.chipState
                    entry.update(busStatus=s.busStatus, tx=s.txErrorCounter, rx=s.rxErrorCounter)
                    key = f"{ch} chip state bus {s.busStatus} tx {s.txErrorCounter} rx {s.rxErrorCounter}"
                    other[key] = other.get(key, 0) + 1
                else:
                    key = f"{ch} tag {ev.tag}"
                    other[key] = other.get(key, 0) + 1
                if len(raw) < 300 and not (ev.tag == 1 and ev.tagData.msg.flags & 0x01 and len(raw) > 40):
                    raw.append(entry)
            summary = {k: " ".join(f"{i:03x}" for i in v) for k, v in frames.items()}
            summary.update(other)
            return {"summary": summary or "nothing", "events": raw}

        self.log.step(f"{name}: receive {seconds} s", call)

    def close(self):
        self.log.step("xlClosePort", lambda: self.xld.xlClosePort(self.port))
        self.log.step("xlCloseDriver", lambda: self.xld.xlCloseDriver())


def scenario_flush(log: Log, serial: int, hw_type: int, count: int, rate: int):
    s = Session(log, serial, hw_type)
    a, b = s.a, s.b
    try:
        s.output_normal(s.all)
        s.bitrate(s.all, rate)
        # The bus must be silent: channel 2 listens actively for a moment.
        s.activate(b)
        s.receive(0.8, "bus check")
        s.deactivate(b)

        log.step("part 1: flush")
        s.activate(a)
        s.receive(0.3, "after activate")
        s.send(a, 0x300, count)
        s.receive(0.6, "no acknowledge")
        s.chip_state(a)
        s.receive(0.3, "chip state")
        s.flush(a)
        s.receive(0.6, "after flush")
        s.activate(b)
        s.receive(0.8, "channel 2 acknowledges")
        s.send(a, 0x320, 3)
        s.receive(0.5, "new frames")
        s.deactivate(s.all)

        log.step("part 2: deactivate and activate")
        s.activate(a)
        s.receive(0.3, "after activate")
        s.send(a, 0x340, count)
        s.receive(0.6, "no acknowledge")
        s.deactivate(a)
        s.receive(0.3, "after deactivate")
        s.activate(b)
        s.receive(0.3, "channel 2 alone")
        s.activate(a)
        s.receive(0.8, "channel 1 active again")
        s.send(a, 0x360, 3)
        s.receive(0.5, "new frames")
        s.deactivate(s.all)

        log.step("part 3: reference without flush")
        s.activate(a)
        s.receive(0.3, "after activate")
        s.send(a, 0x380, count)
        s.receive(0.6, "no acknowledge")
        s.activate(b)
        s.receive(0.8, "channel 2 acknowledges")
        s.deactivate(s.all)
    finally:
        s.close()


def capture(args):
    if args.no_capture:
        scenario_flush(Log(None), args.serial, args.hw_type, args.count, args.bitrate)
        return
    CAPTURES.mkdir(exist_ok=True)
    iface, address = find_device(args.usb_name)
    base = CAPTURES / f"{time.strftime('%Y%m%d_%H%M%S')}_{args.command}"
    pcap = base.with_suffix(".pcap")
    cmd = [USBPCAP, "-d", iface, "--devices", address, "-o", str(pcap)]
    print("capture:", " ".join(cmd), flush=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    # Continue only when the capture file has its header (24 bytes).
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and not (pcap.exists() and pcap.stat().st_size >= 24):
        if proc.poll() is not None:
            raise SystemExit(f"USBPcapCMD ended at once (code {proc.returncode}): administrator rights required")
        time.sleep(0.2)
    if not (pcap.exists() and pcap.stat().st_size >= 24):
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        raise SystemExit("USBPcapCMD writes no capture, sequence not started")
    log = Log(base.with_suffix(".json"))
    try:
        log.step("capture start", None, interface=iface, device=address)
        scenario_flush(log, args.serial, args.hw_type, args.count, args.bitrate)
        log.step("capture stop", None)
    finally:
        time.sleep(0.5)
        # USBPcapCMD starts a writer process of its own; end both.
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        time.sleep(0.5)
        subprocess.run(["taskkill", "/IM", "USBPcapCMD.exe", "/F"], capture_output=True)
        log.save()
    print(f"{pcap}: {pcap.stat().st_size} bytes", flush=True)


def read_pcap(path: Path) -> list[dict]:
    raw = path.read_bytes()
    magic, _, _, _, _, _, linktype = struct.unpack_from("<IHHiIII", raw, 0)
    if magic not in (0xA1B2C3D4, 0xA1B23C4D):
        raise SystemExit(f"not a pcap file: magic 0x{magic:08x}")
    if linktype != 249:
        raise SystemExit(f"link type {linktype}, expected 249 (USBPcap)")
    scale = 1000 if magic == 0xA1B2C3D4 else 1
    packets = []
    off = 24
    while off + 16 <= len(raw):
        sec, frac, incl, _orig = struct.unpack_from("<IIII", raw, off)
        off += 16
        body = raw[off:off + incl]
        off += incl
        if len(body) < 27:
            break
        hlen, _irp, status, _function, info, _bus, device, endpoint, transfer, dlen = struct.unpack_from(
            "<HQIHBHHBBI", body, 0)
        packets.append({"t_ns": sec * 1_000_000_000 + frac * scale, "status": status, "complete": bool(info & 1),
                        "device": device, "ep": endpoint, "transfer": transfer,
                        "stage": body[27] if transfer == 2 and hlen >= 28 else None, "data": body[hlen:hlen + dlen]})
    return packets


def dump(args):
    packets = read_pcap(args.pcap)
    eps = {int(x, 0) for x in args.ep.split(",") if x}
    log = args.pcap.with_suffix(".json")
    steps = json.loads(log.read_text(encoding="utf-8")) if log.exists() else []
    base = steps[0]["t0_ns"] if steps else (packets[0]["t_ns"] if packets else 0)
    si = 0
    hidden = 0
    for p in packets:
        while si < len(steps) and steps[si]["t0_ns"] <= p["t_ns"]:
            print(f"--- {(steps[si]['t0_ns'] - base) / 1e9:8.3f}s {steps[si]['name']}")
            si += 1
        if not p["data"] or (eps and p["ep"] not in eps):
            continue
        # The event endpoint reports counters every 20 ms; shown only on request.
        if p["ep"] == 0x82 and not args.events and 0x82 not in eps:
            hidden += 1
            continue
        stage = f" stage={p['stage']}" if p["stage"] is not None else ""
        status = f" st=0x{p['status']:08x}" if p["status"] else ""
        more = " .." if len(p["data"]) > args.bytes else ""
        print(f"{(p['t_ns'] - base) / 1e9:9.4f} {'<' if p['complete'] else '>'} ep{p['ep']:02x} "
              f"{TRANSFER[p['transfer']]}{stage}{status} len={len(p['data']):4d}  {p['data'][:args.bytes].hex(' ')}{more}")
    for s in steps[si:]:
        print(f"--- {(s['t0_ns'] - base) / 1e9:8.3f}s {s['name']}")
    if hidden:
        print(f"{hidden} packets of the event endpoint 0x82 not shown (--events)")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="XL channels and the devices USBPcap sees; captures and sends nothing")
    f = sub.add_parser("flush", help="capture the transmit queue sequence; sends on the bus")
    f.add_argument("--serial", type=int, default=0, help="serial number, needed with two CANcaseXL attached")
    f.add_argument("--count", type=int, default=10, help="unacknowledged frames per part")
    f.add_argument("--bitrate", type=int, default=500000)
    f.add_argument("--usb-name", default="CANcase", help="part of the device description in USBPcap")
    f.add_argument("--hw-type", type=int, default=HWTYPE_CANCASEXL, help="XL hardware type, 1 = virtual")
    f.add_argument("--no-capture", action="store_true", help="run the sequence without USBPcap")
    d = sub.add_parser("dump", help="print a capture with its step log")
    d.add_argument("pcap", type=Path)
    d.add_argument("--ep", default="", help="endpoints, comma separated: 0x01,0x81")
    d.add_argument("--bytes", type=int, default=32)
    d.add_argument("--events", action="store_true", help="include the event endpoint 0x82")
    args = ap.parse_args()

    if args.command == "list":
        xld, _, _ = xl()
        xld.xlOpenDriver()
        try:
            for c in channels():
                print(f"XL channel {c['index']}: {c['name']} | hwType {c['hwType']} | serial {c['serial']} | "
                      f"hw channel {c['hwChannel']} | {c['transceiver']} | on bus {c['isOnBus']}")
        finally:
            xld.xlCloseDriver()
        for iface, address, display in usbpcap_devices():
            print(f"USBPcap {iface} [{address}] {display}")
    elif args.command == "flush":
        capture(args)
    else:
        dump(args)


if __name__ == "__main__":
    sys.exit(main())
