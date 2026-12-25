"""Simulate fresh and existing installs using an isolated home directory."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("bash") and os.name == "posix", "Bash installer")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = Path(__file__).resolve().parents[1]
        self.paths = [self.home / d / "waygo" for d in (".gemini/config/skills", ".claude/skills")]

    def install(self):
        return subprocess.run(["bash", str(self.root / "install.sh"), "--non-interactive"],
                              env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)

    def test_fresh_and_repeat(self):
        for _ in range(2):
            run = self.install()
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertTrue(all(p.is_symlink() and p.samefile(self.root) for p in self.paths))

    def test_conflict_preserves_existing_checkout_and_makes_no_other_links(self):
        first, second = self.paths
        second.mkdir(parents=True)
        marker = second / "uncommitted"
        marker.write_text("keep")
        self.assertNotEqual(self.install().returncode, 0)
        self.assertFalse(os.path.lexists(first))
        self.assertEqual(marker.read_text(), "keep")

    def test_other_links_and_files_are_not_replaced(self):
        first, second = self.paths
        first.parent.mkdir(parents=True)
        elsewhere = self.home / "other"
        first.symlink_to(elsewhere)
        for target_exists in (False, True):
            if target_exists:
                elsewhere.mkdir()
            self.assertNotEqual(self.install().returncode, 0)
            self.assertEqual(first.readlink(), elsewhere)
            self.assertFalse(os.path.lexists(second))
        first.unlink()
        first.write_text("keep")
        self.assertNotEqual(self.install().returncode, 0)
        self.assertEqual(first.read_text(), "keep")
