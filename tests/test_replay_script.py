"""scripts/replay_from_archive.py against a fake S3."""
import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from unittest import mock

from tests.fakeaws import FakeAws
from warmroute import awsx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SNAP = os.path.join(ROOT, "warmroute", "demo_data", "dusib_snapshot.html")


def load_script():
    spec = importlib.util.spec_from_file_location("replay", os.path.join(ROOT, "scripts", "replay_from_archive.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ReplayScript(unittest.TestCase):
    def setUp(self):
        self.fake = FakeAws()
        with open(SNAP, "rb") as f:
            self.fake.s3[("arch", "archive/dusib/2026-12-17/2026-12-18T01-00-00Z.html")] = {"Body": f.read(), "kw": {}}
        self.env = mock.patch.dict(os.environ, {"ARCHIVE_BUCKET": "arch", "AWS_ENABLED": "true"})
        self.env.start()
        self.mod = load_script()

    def tearDown(self):
        self.env.stop()
        awsx.configure(None)

    def run_script(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.mod.main(list(args), factory=self.fake)
        return code, out.getvalue(), err.getvalue()

    def test_lists_and_downloads_a_night(self):
        code, out, _ = self.run_script("--list")
        self.assertEqual(code, 0)
        self.assertIn("archive/dusib/2026-12-17/", out)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "n.html")
            code, out, _ = self.run_script("--night", "2026-12-17", "--out", path)
            self.assertEqual(code, 0)
            self.assertIn("shelters", out)
            self.assertTrue(os.path.getsize(path) > 1000)

    def test_missing_night_and_failed_s3(self):
        code, _, err = self.run_script("--night", "2020-01-01")
        self.assertEqual(code, 1)
        self.assertIn("No archived report", err)
        self.fake.fail["s3"] = "AccessDenied"
        code, _, err = self.run_script("--night", "2026-12-17")
        self.assertEqual(code, 1)
        self.assertIn("AccessDenied", err)


if __name__ == "__main__":
    unittest.main()
