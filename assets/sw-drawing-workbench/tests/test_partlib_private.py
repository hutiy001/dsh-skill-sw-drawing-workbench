"""Exercise CLI with isolated model libraries, including the override sidecar."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.a, self.b = self.base / "A", self.base / "B"
        self.a.mkdir()
        self.b.mkdir()
        self.idx = self.base / "test.json"
        self.env = dict(os.environ, PARTLIB_INDEX_OVERRIDE=str(self.idx),
                        USERPROFILE=str(self.base), HOME=str(self.base), PYTHONUTF8="1")

    def cli(self, *args, rc=0):
        result = subprocess.run([sys.executable, str(BASE / "scripts/partlib.py"), *map(str, args)],
                                cwd=self.base, env=self.env, capture_output=True, encoding="utf8")
        self.assertEqual(result.returncode, rc, result.stderr)
        return result.stdout

    def test_public_template_only(self):
        folder = BASE / "partlib"
        tracked = subprocess.check_output(["git", "ls-files", "partlib"], cwd=BASE, text=True)
        self.assertEqual(tracked.strip(), "partlib/index.template.json")
        for file in ["config.yaml", "scripts/partlib.py", "SKILL.md"]:
            text = (BASE / file).read_text(encoding="utf8")
            self.assertNotRegex(text, r"(?i)(?:[a-z]:[\\/](?:users|专利)[\\/]|/(?:home|Users)/[^/]+/)")
        self.assertEqual(json.loads((folder / "index.template.json").read_text()),
                         {"schema_version": 2, "roots": [], "entries": []})

    def test_missing_invalid_override(self):
        private = self.base / ".dsh/sw-workbench/partlib"
        private.mkdir(parents=True)
        original = json.dumps({"root": str(self.a), "items": []})
        (private / "index.json").write_text(original)
        self.cli("search", "--q", "a", rc=56)
        self.idx.write_text("broken")
        self.cli("search", "--q", "a", rc=56)
        self.cli("scan", rc=56)
        self.assertEqual((private / "index.json").read_text(), original)
        self.assertFalse((private / "roots.json").exists())

    def test_empty_and_stale(self):
        self.cli("init", "--root", self.a)
        self.cli("scan")
        self.assertEqual(json.loads(self.cli("search", "--q", "x"))["count"], 0)
        self.a.rmdir()
        self.cli("search", "--q", "x", rc=59)

    def test_two_roots_and_removal(self):
        for folder in [self.a, self.b]:
            (folder / "gear.step").write_bytes(folder.name.encode())
        self.cli("init", "--root", self.a)
        self.cli("roots", "add", self.b, "--label", "extra")
        self.cli("scan", "--check-hash")
        result = json.loads(self.cli("search", "--q", "gear"))
        self.assertEqual({r["label"] for r in result["hits"]}, {"A", "extra"})
        self.assertNotIn(str(self.a).replace(chr(92), "/"), self.idx.read_text().replace(chr(92)*2, "/"))
        dest = self.base / "out"
        self.cli("fetch", "--q", "gear", "--n", 2, "--out", dest, "--check-hash")
        self.assertEqual({p.read_bytes() for p in dest.iterdir()}, {b"A", b"B"})
        rows = json.loads(self.cli("roots", "list"))
        self.cli("roots", "remove", rows[1]["root_id"], "--yes")
        self.assertEqual((self.b / "gear.step").read_bytes(), b"B")
        self.cli("scan")
        self.assertEqual(json.loads(self.cli("search", "--q", "gear"))["count"], 1)

    def test_digest_tampering(self):
        src = self.a / "wheel.step"
        src.write_bytes(b"part")
        self.cli("rebuild", "--root", self.a, "--check-hash")
        data = json.loads(self.idx.read_text())
        self.assertEqual(data["entries"][0]["sha256"], hashlib.sha256(b"part").hexdigest())
        data["entries"][0]["sha256"] = "0" * 64
        self.idx.write_text(json.dumps(data))
        self.cli("fetch", "--q", "wheel", "--check-hash", rc=55)
        self.assertFalse((self.base / src.name).exists())
        self.assertEqual(src.read_bytes(), b"part")

    def test_legacy_and_migration(self):
        (self.a / "gear.step").write_bytes(b"original")
        original = json.dumps({"root": str(self.a), "items": []})
        self.idx.write_text(original)
        self.cli("search", "--q", "gear")
        self.cli("rebuild", "--migrate")
        self.assertEqual(Path(str(self.idx) + ".v1.bak").read_text(), original)
        self.assertEqual(json.loads(self.idx.read_text())["count"], 1)

    def test_refuse_escape_and_in_place_changes(self):
        src = self.a / "gear.step"
        src.write_bytes(b"orig")
        self.cli("scan", "--root", self.a)
        self.cli("fetch", "--q", "gear", "--out", self.a, rc=55)
        self.cli("scale", "--file", src, "--out", src, "--target-dim", 2, rc=54)
        data = json.loads(self.idx.read_text())
        data["entries"][0]["rel_path"] = "../test.json"
        self.idx.write_text(json.dumps(data))
        self.cli("fetch", "--q", "gear", rc=55)
        self.assertEqual(src.read_bytes(), b"orig")

    def test_exact_fetch_with_duplicate_names_and_one_offline_library(self):
        for folder in [self.a, self.b]:
            (folder / "gear.step").write_bytes(folder.name.encode())
        self.cli("scan", "--root", self.a, "--root", self.b)
        selected = json.loads(self.cli("search", "--q", "gear"))["hits"][1]
        self.a.rename(self.base / "offline")
        flags = ["--q", "gear", "--root-id", selected["root_id"],
                 "--rel-path", selected["rel_path"]]
        self.assertTrue(os.path.samefile(json.loads(self.cli("search", *flags))["root"], self.b))
        self.assertEqual(Path(json.loads(self.cli("fetch", *flags))["copied"]["dst"]).read_bytes(), b"B")
        self.cli("fetch", *flags, "--out", self.b / "new", rc=55)
        self.assertFalse((self.b / "new").exists())

    def test_repeated_fetch_never_overwrites_edits(self):
        original = self.a / "sample.sldprt"
        original.write_bytes(b"unchanged")
        self.cli("scan", "--root", self.a)
        for _ in range(4):
            copy = Path(json.loads(self.cli("fetch", "--q", "sample"))["copied"]["dst"])
            self.assertEqual(copy.read_bytes(), b"unchanged")
            copy.write_bytes(b"edited")
        self.assertEqual(len(list(self.base.glob("sample*.sldprt"))), 4)
        self.assertEqual(original.read_bytes(), b"unchanged")

    def test_v1_uppercase_extension_and_library_guard(self):
        (self.a / "gear.STEP").write_bytes(b"sample")
        row = dict(name="gear", category="parts", size_kb=1, ext="STEP", rel_path="gear.STEP")
        self.idx.write_text(json.dumps(dict(root=str(self.a), items=[row])))
        self.assertEqual(json.loads(self.cli("search", "--ext", "step"))["count"], 1)
        self.cli("scale", "--file", self.a / "gear.STEP", "--target-dim", 2,
                 "--out", self.a / "scaled.step", rc=54)

    @unittest.skipUnless(importlib.util.find_spec("trimesh"), "mesh dependency")
    def test_default_scale_adjacent_to_workspace_copy(self):
        (self.a / "test.obj").write_text("v 0 0 0\nv 2 0 0\nv 0 1 0\nf 1 2 3\n")
        self.cli("scan", "--root", self.a)
        dest = self.base / "work"
        self.cli("fetch", "--q", "test", "--out", dest)
        result = json.loads(self.cli("scale", "--file", dest / "test.obj", "--target-dim", 4))
        self.assertTrue(os.path.samefile(result["out"], dest / "test_scaled.obj"))
        self.assertEqual(result["size_after_mm"][0], 4)
