"""Regression tests for SolidWorks typelib discovery and comtypes cache repair.

These tests are offline and never launch SolidWorks or create CAD documents.
"""
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import sw_native


class TypelibDiscoveryTests(unittest.TestCase):
    def test_registry_install_folder_is_used_for_tlb(self):
        with tempfile.TemporaryDirectory() as root:
            tlb = os.path.join(root, "sldworks.tlb")
            with open(tlb, "wb") as handle:
                handle.write(b"test typelib")
            with mock.patch.object(sw_native, "registry_sw_path", return_value=root), \
                 mock.patch.object(sw_native, "TLB_CANDIDATES", []), \
                 mock.patch.dict(os.environ, {"SW_TLB": ""}):
                self.assertEqual(sw_native.find_typelib(), os.path.abspath(tlb))

    def test_explicit_valid_sw_tlb_has_priority(self):
        with tempfile.TemporaryDirectory() as root:
            explicit = os.path.join(root, "custom.tlb")
            discovered = os.path.join(root, "sldworks.tlb")
            for path in (explicit, discovered):
                with open(path, "wb") as handle:
                    handle.write(b"x")
            with mock.patch.object(sw_native, "registry_sw_path", return_value=root), \
                 mock.patch.object(sw_native, "TLB_CANDIDATES", []), \
                 mock.patch.dict(os.environ, {"SW_TLB": explicit}):
                self.assertEqual(sw_native.find_typelib(), os.path.abspath(explicit))


class TypelibEncodingTests(unittest.TestCase):
    def _fake_comtypes(self, root):
        package = types.ModuleType("comtypes")
        package.__file__ = os.path.join(root, "__init__.py")
        package.__path__ = []
        with open(package.__file__, "w", encoding="utf-8") as handle:
            handle.write("# fake package\n")
        return package

    def test_utf8_bytes_with_mbcs_cookie_are_repaired_atomically(self):
        with tempfile.TemporaryDirectory() as root:
            gen = os.path.join(root, "gen")
            os.makedirs(gen)
            package = self._fake_comtypes(root)
            target = os.path.join(gen, "_83A33D31_test.py")
            original = "# -*- coding: mbcs -*-\nNAME = '中文接口'\n".encode("utf-8")
            with open(target, "wb") as handle:
                handle.write(original)
            untouched = os.path.join(gen, "_OTHER_test.py")
            with open(untouched, "wb") as handle:
                handle.write(original)
            with mock.patch.dict(sys.modules, {"comtypes": package}):
                changed = sw_native._repair_typelib_encoding()
            self.assertEqual(changed, [target])
            with open(target, "rb") as handle:
                fixed = handle.read()
            self.assertTrue(fixed.startswith(b"# -*- coding: utf-8 -*-"))
            self.assertIn("中文接口".encode("utf-8"), fixed)
            with open(untouched, "rb") as handle:
                self.assertEqual(handle.read(), original)

    def test_decode_failure_fails_closed_without_mutating_source(self):
        with tempfile.TemporaryDirectory() as root:
            gen = os.path.join(root, "gen")
            os.makedirs(gen)
            package = self._fake_comtypes(root)
            target = os.path.join(gen, "_83A33D31_bad.py")
            original = b"# -*- coding: mbcs -*-\nVALUE = 'untouched'\n"
            with open(target, "wb") as handle:
                handle.write(original)
            with mock.patch.dict(sys.modules, {"comtypes": package}), \
                 mock.patch.object(sw_native, "_decode_typelib_source",
                                   side_effect=UnicodeError("forced undecodable source")):
                with self.assertRaises(UnicodeError):
                    sw_native._repair_typelib_encoding()
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), original)

    def test_generated_file_is_repaired_after_first_import_failure(self):
        with tempfile.TemporaryDirectory() as root:
            gen = os.path.join(root, "gen")
            os.makedirs(gen)
            package = self._fake_comtypes(root)
            target = os.path.join(gen, "_83A33D31_generated.py")
            sentinel = object()
            calls = []
            client = types.ModuleType("comtypes.client")
            def fake_get_module(_tlb):
                calls.append(_tlb)
                if len(calls) == 1:
                    with open(target, "wb") as handle:
                        handle.write("# -*- coding: mbcs -*-\nVALUE = '中文'\n".encode("utf-8"))
                    raise SyntaxError("mbcs codec cannot decode generated wrapper")
                return sentinel
            client.GetModule = fake_get_module
            package.client = client
            with mock.patch.dict(sys.modules, {
                "comtypes": package, "comtypes.client": client,
            }), mock.patch.object(sw_native, "find_typelib", return_value="fake.tlb"), \
                 mock.patch.object(sw_native, "_MOD", None):
                result = sw_native.load_typelib()
            self.assertIs(result, sentinel)
            self.assertEqual(len(calls), 2)
            with open(target, "rb") as handle:
                self.assertTrue(handle.read().startswith(b"# -*- coding: utf-8 -*-"))


if __name__ == "__main__":
    unittest.main()
