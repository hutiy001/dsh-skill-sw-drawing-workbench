"""Regression tests for TOOLBOX_ROOT_OVERRIDE and selftest environment hygiene.

Fully offline: never launches SolidWorks, never creates CAD documents.
Covers the review follow-up on the hermetic Toolbox root override:

1. A valid TOOLBOX_ROOT_OVERRIDE (GB directory present) must win over the
   normal system candidates.
2. An invalid TOOLBOX_ROOT_OVERRIDE (no GB directory) must fail with
   TOOLBOX_NOT_FOUND(59) and must NOT fall back to another candidate root.
3. Clearing TOOLBOX_ROOT_OVERRIDE must restore normal system detection.
4. Running selftest in-process must restore the caller's environment
   (TOOLBOX_ROOT_OVERRIDE / PARTLIB_INDEX_OVERRIDE) when it finishes.
"""
import io
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import toolbox  # noqa: E402


def _make_gb_root(base, name):
    """Create <base>/<name>/GB/ (directory only, no CAD files)."""
    root = os.path.join(base, name)
    os.makedirs(os.path.join(root, "GB", "bolts and screws"))
    return root


class ToolboxRootOverrideTests(unittest.TestCase):
    def test_valid_override_is_used_instead_of_system_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            override_root = _make_gb_root(tmp, "override_root")
            system_root = _make_gb_root(tmp, "system_root")
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"TOOLBOX_ROOT_OVERRIDE": override_root}), \
                 mock.patch.object(toolbox, "TOOLBOX_ROOT_CANDIDATES", [system_root]), \
                 redirect_stdout(out):
                rc = toolbox.main(["locate"])
            self.assertEqual(rc, toolbox.EXIT_OK)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["toolbox_root"], override_root)
            self.assertNotEqual(payload["toolbox_root"], system_root)
            self.assertNotEqual(toolbox.find_toolbox_root(), system_root)

    def test_invalid_override_returns_59_without_falling_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Override root exists but has no GB sub-directory.
            bad_override = os.path.join(tmp, "override_without_gb")
            os.makedirs(bad_override)
            system_root = _make_gb_root(tmp, "system_root")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"TOOLBOX_ROOT_OVERRIDE": bad_override}), \
                 mock.patch.object(toolbox, "TOOLBOX_ROOT_CANDIDATES", [system_root]):
                self.assertEqual(toolbox.find_toolbox_root(), "")
                with redirect_stdout(out), redirect_stderr(err):
                    with self.assertRaises(SystemExit) as raised:
                        toolbox.main(["locate"])
            self.assertEqual(raised.exception.code, 59)
            self.assertEqual(raised.exception.code, toolbox.EXIT_TOOLBOX_NOT_FOUND)
            self.assertIn("TOOLBOX_NOT_FOUND", err.getvalue())
            self.assertNotIn(system_root, out.getvalue())

    def test_missing_override_directory_returns_59(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_override = os.path.join(tmp, "does_not_exist")
            system_root = _make_gb_root(tmp, "system_root")
            with mock.patch.dict(os.environ, {"TOOLBOX_ROOT_OVERRIDE": missing_override}), \
                 mock.patch.object(toolbox, "TOOLBOX_ROOT_CANDIDATES", [system_root]):
                self.assertEqual(toolbox.find_toolbox_root(), "")

    def test_clearing_override_restores_system_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            override_root = _make_gb_root(tmp, "override_root")
            missing_candidate = os.path.join(tmp, "no_such_candidate")
            system_root = _make_gb_root(tmp, "system_root")
            with mock.patch.object(toolbox, "TOOLBOX_ROOT_CANDIDATES",
                                   [missing_candidate, system_root]):
                # Override active -> only the override is consulted.
                with mock.patch.dict(os.environ, {"TOOLBOX_ROOT_OVERRIDE": override_root}):
                    self.assertEqual(toolbox.find_toolbox_root(), override_root)
                # Variable removed -> normal candidate detection resumes.
                without_override = dict(
                    (k, v) for k, v in os.environ.items()
                    if k != "TOOLBOX_ROOT_OVERRIDE")
                with mock.patch.dict(os.environ, without_override, clear=True):
                    self.assertEqual(toolbox.find_toolbox_root(), system_root)
                # Empty value behaves like cleared.
                with mock.patch.dict(os.environ, {"TOOLBOX_ROOT_OVERRIDE": ""}):
                    self.assertEqual(toolbox.find_toolbox_root(), system_root)


_SELFTEST_ENV_PROBE = r'''
import json
import os
import sys

sys.path.insert(0, sys.argv[1])
sys.argv = ["selftest.py"]
import selftest

rc = selftest.main()
probe = {
    "rc": rc,
    "toolbox_override": os.environ.get("TOOLBOX_ROOT_OVERRIDE"),
    "partlib_override": os.environ.get("PARTLIB_INDEX_OVERRIDE"),
}
sys.stdout.write("\nSWWB_ENV_PROBE " + json.dumps(probe, ensure_ascii=False) + "\n")
sys.stdout.flush()
sys.exit(rc)
'''


class SelftestEnvironmentHygieneTests(unittest.TestCase):
    def test_selftest_restores_caller_environment_when_finished(self):
        # selftest --full aborts in preflight_deps when numpy/trimesh are not
        # installed (e.g. the minimal core-and-bundle CI job).  The real
        # run happens in selftest-gates where those dependencies exist; here we
        # skip instead of asserting an unrelated dependency-preflight failure.
        missing = [name for name in ("numpy", "trimesh")
                   if importlib.util.find_spec(name) is None]
        if missing:
            self.skipTest("selftest --full needs %s (covered by selftest-gates)"
                          % "/".join(missing))
        with tempfile.TemporaryDirectory(prefix="swwb_env_test_") as root:
            caller_toolbox = _make_gb_root(root, "caller_toolbox")
            caller_partlib = os.path.join(root, "caller_partlib_index.json")
            env = dict(os.environ)
            env["TOOLBOX_ROOT_OVERRIDE"] = caller_toolbox
            env["PARTLIB_INDEX_OVERRIDE"] = caller_partlib
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                [sys.executable, "-c", _SELFTEST_ENV_PROBE, SCRIPTS],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            output = proc.stdout.decode("utf-8", "replace")
            self.assertEqual(proc.returncode, 0, output[-3000:])
            markers = [line for line in output.splitlines()
                       if line.startswith("SWWB_ENV_PROBE ")]
            self.assertEqual(len(markers), 1, output[-3000:])
            probe = json.loads(markers[0][len("SWWB_ENV_PROBE "):])
            self.assertEqual(probe["rc"], 0)
            # Caller values must be restored verbatim, not replaced by the
            # selftest temp roots and not deleted.
            self.assertEqual(probe["toolbox_override"], caller_toolbox)
            self.assertNotIn("sw2024-selftest-", probe["toolbox_override"])
            self.assertEqual(probe["partlib_override"], caller_partlib)
            self.assertNotIn("sw2024-selftest-", probe["partlib_override"])

if __name__ == "__main__":
    unittest.main()
