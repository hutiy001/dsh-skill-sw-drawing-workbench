"""Offline SW2024 fault injection. Never start a COM server."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sw_native as n
import build_assembly as builder
import export_step as step


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.sw = MagicMock()
        self.sw.GetProcessID.return_value = 22
        self.sw.RevisionNumber.return_value = "32.0.1"
        for target, attr in [("sw_native.load_typelib", "tlb"),
                             ("sw_native.running_sldworks_pids", "pids"),
                             ("comtypes.client.GetActiveObject", "rot"),
                             ("comtypes.client.CreateObject", "create")]:
            ctx = patch(target)
            setattr(self, attr, ctx.start())
            self.addCleanup(ctx.stop)
        self.pids.return_value = [22]
        self.rot.return_value = self.create.return_value = self.sw

    def test_old_process_survives_new_activation(self):
        self.pids.side_effect = [[11], [11, 22]]
        self.rot.side_effect = OSError(22, "ROT unavailable", None, -2147221021)
        self.assertEqual(n.connect()[1], "create")

    def test_wrong_release(self):
        self.sw.RevisionNumber.return_value = "33.0"
        with self.assertRaises(RuntimeError):
            n.connect()

    def test_ambiguous_session(self):
        self.pids.return_value = [11, 22]
        with self.assertRaises(RuntimeError):
            n.connect()
        self.rot.assert_not_called()
        self.assertIs(n.connect(target_pid=22)[0], self.sw)

    def test_wrong_pid(self):
        with self.assertRaises(RuntimeError):
            n.connect(target_pid=11)

    def test_disconnected_server(self):
        err = OSError("disconnected")
        err.hresult = -2147417848
        self.rot.side_effect = err
        with self.assertRaises(OSError):
            n.connect()
        self.create.assert_not_called()

    def test_reconnect_changed_pid(self):
        n.connect(target_pid=22)
        self.sw.GetProcessID.return_value = 33
        with self.assertRaises(RuntimeError):
            n.connect(target_pid=22)


class DocumentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "source.SLDASM")
        Path(self.path).write_bytes(b"original")
        self.sw = MagicMock()
        self.doc = self.sw.IActiveDoc2
        self.doc.GetPathName.return_value = self.path
        self.doc.GetTitle.return_value = "source"
        self.doc.GetType.return_value = 2
        self.sw.GetDocumentCount.return_value = 1
        self.sw.IGetFirstDocument2.return_value = self.doc
        self.doc.IGetNext.return_value = None
        self.sw.OpenDoc6.return_value = [1, 0, None]

    def test_failed_new_does_not_reuse_active(self):
        self.sw.INewDocument.side_effect = OSError("failed")
        with patch.object(n, "load_typelib"), self.assertRaises(OSError):
            n.new_assembly(self.sw, self.path)
        self.doc.QueryInterface.assert_not_called()

    def test_silent_new_failure_unsaved_document(self):
        self.doc.GetPathName.return_value = ""
        with patch.object(n, "load_typelib"), self.assertRaises(RuntimeError):
            n.new_assembly(self.sw, self.path)

    def test_failed_reopen_does_not_verify_or_close(self):
        self.assertFalse(builder.verify_saved(self.sw, self.path, 0, 0, lambda _: None))
        self.sw.OpenDoc6.assert_called_once()
        self.sw.CloseDoc.assert_not_called()
        self.assertEqual(list(Path(self.path).parent.iterdir()), [Path(self.path)])

    def test_dirty_user_doc_never_closed(self):
        self.doc.GetSaveFlag.return_value = True
        with self.assertRaises(RuntimeError):
            n.close_owned(self.sw, self.doc, self.path, [self.doc])
        self.sw.CloseDoc.assert_not_called()

    def test_same_title_different_path(self):
        self.sw.OpenDoc6.return_value = [0, 0, self.doc]
        with self.assertRaises(RuntimeError):
            n.open_checked(self.sw, os.path.join("other", "source.SLDASM"), 2)

    def test_com_error_even_with_doc(self):
        self.sw.OpenDoc6.return_value = [1, 0, self.doc]
        with self.assertRaises(RuntimeError):
            n.open_checked(self.sw, self.path, 2)

    def test_open_output_protected(self):
        with self.assertRaises(RuntimeError):
            n.guard_output(self.sw, self.path)

    def test_failed_save_rolls_back(self):
        def fail(*args):
            Path(self.path).write_bytes(b"partial")
            return 1
        self.doc.SaveAs3.side_effect = fail
        self.assertFalse(n.save_as(self.doc, self.path))
        self.assertEqual(Path(self.path).read_bytes(), b"original")
        self.doc.Save3.assert_not_called()

    def test_step_failed_save_rejects_partial(self):
        def fail(*args):
            Path(self.path).write_bytes(b"partial")
            return [2, 0, True]
        self.doc.Extension.SaveAs.side_effect = fail
        self.assertFalse(step.save_routes(self.doc, self.path)[0])
        self.assertEqual(Path(self.path).read_bytes(), b"original")

    def test_step_open_failure_never_exports(self):
        with patch.object(n, "connect", return_value=(self.sw, "attach")), patch.object(step, "_export") as export:
            code, _ = step.run(self.path, "stageG", os.path.dirname(self.path))
            self.assertEqual(code, step.EXIT_OPEN_FAILED)
            export.assert_not_called()

    def test_restore_ap_after_exception(self):
        self.sw.GetUserPreferenceIntegerValue.side_effect = [203, 214, 203]
        with patch.object(n, "load_typelib"), patch.object(n, "components", return_value=[1]), \
                patch.object(step, "_write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            step._export(self.sw, self.doc, self.path, "G", ".", False, None, None)
        self.sw.SetUserPreferenceIntegerValue.assert_called_with(step.SW_STEP_AP, 203)

    def test_window_switch_same_title(self):
        other = MagicMock()
        other.GetTitle.return_value = "source"
        with self.assertRaises(RuntimeError):
            n.require_active(self.sw, other)

    def test_dispatch_rejects_preexisting(self):
        with patch.object(n, "dispatch_identity", return_value=7):
            self.assertFalse(n.dispatch_owned(self.sw, self.doc, [self.doc]))

    def test_incomplete_snapshot(self):
        self.sw.GetDocumentCount.return_value = 2
        with self.assertRaises(RuntimeError):
            n.documents(self.sw)
