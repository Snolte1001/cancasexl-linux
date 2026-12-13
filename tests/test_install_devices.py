"""Check the device checks of the installer without root, a device or system changes."""
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEST = "opt/cancasexl-autostart"
LEGACY = ("etc/udev/rules.d/80-cancasexl-kernel.rules",
          "etc/systemd/system/cancasexl-prepare@.service",
          "etc/systemd/system/cancasexl-resume.service",
          "usr/lib/systemd/system-sleep/cancasexl",
          f"{DEST}/prepare.sh", f"{DEST}/resume.sh", f"{DEST}/firmware")
REFUSED = "Unplug all CANcase XL devices before this update"


def block(start, end):
    source = (ROOT / "kernel/install-autostart.sh").read_text()
    return source[source.index(start):source.index(end)]


DEVICE_CHECK = block("# A connected CANcase XL may stay connected", "# End of the device check.")
INTERFACE_CHECK = block("# The module stays loaded.", "# End of the interface check.")


class Tree(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = pathlib.Path(self.directory.name)
        (self.path / "sys/bus/usb/devices").mkdir(parents=True)
        (self.path / DEST).mkdir(parents=True)

    def usb(self, name, vendor="1248", product="1001", interfaces=()):
        device = self.path / "sys/bus/usb/devices" / name
        device.mkdir()
        (device / "idVendor").write_text(vendor + "\n")
        (device / "idProduct").write_text(product + "\n")
        for interface in interfaces:
            (device / f"{name}:2.0/net/{interface}").mkdir(parents=True)

    def part(self, name):
        file = self.path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("")

    def module(self, version):
        """Loaded module; None: without a version entry."""
        directory = self.path / "sys/module/cancasexl"
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
        if version is not None:
            (directory / "version").write_text(version + "\n")

    def run_script(self, body):
        script = f'''set -Eeuo pipefail
ROOT={self.path} DEST={self.path}/{DEST}
die() {{ printf 'Error: %s\\n' "$*" >&2; exit 1; }}
''' + body
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


class DeviceCheck(Tree):
    def check(self):
        return self.run_script(DEVICE_CHECK + "printf 'passed\\n'\n")

    def assertPassed(self, result):
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "passed\n", ""))

    def assertRefused(self, result, reason):
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn(REFUSED, result.stderr)
        self.assertIn(reason, result.stderr)

    def test_nothing_connected_nothing_installed(self):
        self.assertPassed(self.check())

    def test_connected_device_without_an_installation(self):
        self.usb("1-1.1")
        self.assertPassed(self.check())

    def test_connected_device_with_the_module_of_this_series_loaded(self):
        self.usb("1-1.1", interfaces=("can059012_1", "can059012_2"))
        # A leading zero must not be read as an octal number.
        for version in ("0.2.0", "0.2.2", "0.08.1", "0.10.0", "1.0.0"):
            with self.subTest(version=version):
                self.module(version)
                self.assertPassed(self.check())

    def test_each_part_of_an_old_installation_refuses_a_connected_device(self):
        self.usb("1-1.1")
        for name in LEGACY:
            with self.subTest(part=name):
                self.part(name)
                try:
                    self.assertRefused(self.check(), f"{self.path}/{name}")
                finally:
                    (self.path / name).unlink()
        self.assertPassed(self.check())

    def test_dangling_link_of_an_old_installation_counts(self):
        self.usb("1-1.1")
        link = self.path / LEGACY[0]
        link.parent.mkdir(parents=True)
        link.symlink_to(self.path / "missing")
        self.assertRefused(self.check(), str(link))

    def test_old_installation_with_the_device_unplugged_is_updated(self):
        for name in LEGACY:
            self.part(name)
        self.module("0.1.23")
        self.assertPassed(self.check())

    def test_other_usb_devices_do_not_count(self):
        self.part(LEGACY[0])
        self.usb("1-1.2", product="1061")
        self.usb("1-1.3", vendor="0c72", product="1001")
        (self.path / "sys/bus/usb/devices/usb1").mkdir()
        self.assertPassed(self.check())

    def test_loaded_module_of_an_old_version_refuses_a_connected_device(self):
        self.usb("1-1.1")
        for version, reason in (("0.1.23", "loaded module 0.1.23"), ("0.1.9", "loaded module 0.1.9"),
                                ("0.01.23", "loaded module 0.01.23"), ("garbage", "loaded module garbage"),
                                (None, "loaded module without version")):
            with self.subTest(version=version):
                self.module(version)
                self.assertRefused(self.check(), reason)

    def test_second_device_is_refused_as_well(self):
        self.part(LEGACY[1])
        self.usb("1-1.2", product="1061")
        self.usb("2-1")
        self.assertRefused(self.check(), LEGACY[1])


class InterfaceCheck(Tree):
    def check(self, sleep=":"):
        function = DEVICE_CHECK[DEVICE_CHECK.index("cancase_devices() {"):DEVICE_CHECK.index("legacy=\n")]
        return self.run_script(f"calls=0\nsleep() {{ calls=$((calls + 1)); {sleep}; }}\n"
                               + function + INTERFACE_CHECK + "printf 'sleeps=%s\\n' \"$calls\"\n")

    def test_no_device(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Connect the CANcase XL now", result.stdout)
        self.assertIn("sleeps=0\n", result.stdout)

    def test_device_with_interfaces(self):
        self.usb("1-1.1", interfaces=("can059012_1", "can059012_2"))
        self.usb("1-1.2", product="1061")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("has taken over the connected CANcase XL", result.stdout)
        self.assertIn("sleeps=0\n", result.stdout)

    def test_interfaces_that_come_later_are_waited_for(self):
        self.usb("1-1.1")
        late = self.path / "sys/bus/usb/devices/1-1.1/1-1.1:2.0/net/can059012_1"
        result = self.check(sleep=f'if (( calls == 4 )); then mkdir -p "{late}"; fi')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("has taken over the connected CANcase XL", result.stdout)
        self.assertIn("sleeps=4\n", result.stdout)

    def test_device_without_interfaces_is_reported_after_the_wait(self):
        self.usb("1-1.1", interfaces=("can059012_1",))
        self.usb("2-1")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("a connected CANcase XL has no CAN interfaces", result.stdout)
        self.assertNotIn("has taken over", result.stdout)
        self.assertIn("sleeps=75\n", result.stdout)


if __name__ == "__main__":
    unittest.main()
