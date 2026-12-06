"""Check the removal of older DKMS versions without root, DKMS or system changes."""
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CURRENT = "0.1.23"


class Cleanup(unittest.TestCase):
    def run_cleanup(self, recorded, dkms_result=0):
        source = (ROOT / "kernel/install-dkms.sh").read_text()
        block = source[source.index("# Remove older versions recorded by this installer"):
                       source.index("[[ $(modinfo -F version")]
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        path = pathlib.Path(self.directory.name)
        for name in ("dest", "tree/0.1.21", f"tree/{CURRENT}", "tree/9.9.9",
                     "src/cancasexl-0.1.20", "src/cancasexl-0.1.21", "src/cancasexl-0.1.22",
                     f"src/cancasexl-{CURRENT}", "src/cancasexl-9.9.9"):
            (path / name).mkdir(parents=True)
        # 0.1.22 is recorded but its source tree carries no installer marker.
        for version in ("0.1.20", "0.1.21", CURRENT, "9.9.9"):
            (path / f"src/cancasexl-{version}/.cancasexl-managed").write_text("")
        (path / "dest/dkms-versions").write_text(recorded)
        script = f'''set -Eeuo pipefail
DEST={path}/dest SOURCE_ROOT={path}/src DKMS_TREE={path}/tree VERSION={CURRENT}
dkms() {{ printf '%s\\n' "$*" >> {path}/calls; [[ {dkms_result} == 0 ]] || return {dkms_result}; rm -rf -- "$DKMS_TREE/$5"; }}
'''
        result = subprocess.run(["bash", "-c", script + block], capture_output=True, text=True)
        calls = (path / "calls").read_text().splitlines() if (path / "calls").exists() else []
        return result, path, calls

    def test_recorded_older_versions_are_removed(self):
        result, path, calls = self.run_cleanup(f"0.1.20\n0.1.21\n0.1.22\n{CURRENT}\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        # 0.1.20 and 0.1.22 are not in the DKMS tree: only 0.1.21 is removed there.
        self.assertEqual(calls, ["remove -m cancasexl -v 0.1.21 --all"])
        self.assertFalse((path / "tree/0.1.21").exists())
        self.assertFalse((path / "src/cancasexl-0.1.20").exists())
        self.assertFalse((path / "src/cancasexl-0.1.21").exists())
        self.assertTrue((path / "src/cancasexl-0.1.22").is_dir(), "unmanaged source tree must stay")
        self.assertTrue((path / f"src/cancasexl-{CURRENT}").is_dir())
        self.assertTrue((path / f"tree/{CURRENT}").is_dir())
        self.assertEqual((path / "dest/dkms-versions").read_text(), f"{CURRENT}\n")

    def test_unrecorded_versions_and_invalid_lines_stay(self):
        result, path, calls = self.run_cleanup(f"../../etc\n\n9.9.9 \n{CURRENT}\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        self.assertTrue((path / "tree/9.9.9").is_dir())
        self.assertTrue((path / "src/cancasexl-9.9.9").is_dir())
        self.assertTrue((path / "src/cancasexl-0.1.21").is_dir())
        self.assertEqual((path / "dest/dkms-versions").read_text(), f"{CURRENT}\n")

    def test_failed_removal_keeps_the_record(self):
        recorded = f"0.1.21\n{CURRENT}\n"
        result, path, calls = self.run_cleanup(recorded, dkms_result=3)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, ["remove -m cancasexl -v 0.1.21 --all"])
        self.assertTrue((path / "src/cancasexl-0.1.21").is_dir())
        self.assertEqual((path / "dest/dkms-versions").read_text(), recorded)


if __name__ == "__main__":
    unittest.main()
