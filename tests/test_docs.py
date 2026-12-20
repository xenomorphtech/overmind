import subprocess
import sys
import unittest
from pathlib import Path


class DocsTest(unittest.TestCase):
    def test_help_points_to_bundled_guide(self):
        def cli(*args):
            return subprocess.check_output([sys.executable, "-m", "overmind", *args], text=True)

        path = Path(cli("docs", "--path").strip())
        self.assertTrue(path.is_absolute())
        self.assertEqual(path.suffix, ".md")
        self.assertIn(str(path), cli("--help"))
        guide = cli("docs")
        self.assertEqual(guide, path.read_text(encoding="utf-8"))
        self.assertIn("overmind reserve", guide)
        self.assertIn("register_theorem", guide)
