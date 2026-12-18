import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from overmind.cli import main


class NeonReviewTest(unittest.TestCase):
    @patch("overmind.cli.report", return_value="Proof to review")
    @patch("overmind.cli.Overmind")
    @patch("overmind.cli.Config.load")
    @patch("overmind.cli.subprocess.run")
    def test_review_run(self, run, load, overmind, report):
        def review(command, cwd, **kwargs):
            self.assertEqual(command[0], "agy")
            self.assertIn("gemini-4-neon-high", command)
            self.assertIn("--sandbox", command)
            self.assertEqual(Path(cwd, "report.md").read_text(), "Proof to review")
            return subprocess.CompletedProcess(command, 0, "Gap found")

        run.side_effect = review
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(main(["neon-review", "r1", "--effort", "high"]), 0)
        overmind.return_value.tree.assert_called_once_with("r1")
        self.assertEqual(output.getvalue(), "Gap found\n")
        self.assertFalse(Path(run.call_args.kwargs["cwd"]).exists())

    @patch("overmind.cli.subprocess.run")
    def test_failure(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, "partial")
        with patch("sys.stderr", new_callable=StringIO) as err, redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["neon-review", "--file", __file__]), 1)
        self.assertIn("agy exited", err.getvalue())
        self.assertFalse(out.getvalue())
