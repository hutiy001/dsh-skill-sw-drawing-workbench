# -*- coding: utf-8 -*-
"""sw_native.connect() 的 Attach/Create 判定回归测试（离线，不启动 SW）。

背景（SW2024 真机实测）：COM 拉起的 SW 不进 ROT（api_quirks §21），
GetActiveObject 会失败；但 SW 单实例，CreateObject 会连回已在运行的进程。
旧实现只看 GetActiveObject 是否成功，把"连回已有进程"误报成 create，
导致 COM-03（已启动后 Attach）按 how=="attach" 判定时失败。
"""
import os
import subprocess
import sys
import types
import unittest
from unittest import mock

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import sw_native


class _FakeSW:
    def __init__(self):
        self.Visible = False
        self.pid = 111

    def GetProcessID(self):
        return self.pid

    def RevisionNumber(self):
        return "32.0.1"


def _fake_typelib():
    return types.SimpleNamespace(ISldWorks=object())


class ConnectAttachClassificationTests(unittest.TestCase):
    def setUp(self):
        self.sw = _FakeSW()

    def test_getactiveobject_success_is_attach_without_create(self):
        with mock.patch.object(sw_native, "load_typelib", return_value=_fake_typelib()), \
             mock.patch.object(sw_native, "running_sldworks_pids", return_value=[111]), \
             mock.patch("comtypes.client.GetActiveObject", return_value=self.sw) as ga, \
             mock.patch("comtypes.client.CreateObject") as co:
            got, how = sw_native.connect(visible=False)
        self.assertIs(got, self.sw)
        self.assertEqual(how, "attach")
        ga.assert_called_once()
        co.assert_not_called()

    def test_rot_miss_but_existing_process_reused_is_attach(self):
        self.sw.pid = 5696
        with mock.patch.object(sw_native, "load_typelib", return_value=_fake_typelib()), \
             mock.patch.object(sw_native, "running_sldworks_pids", side_effect=[[5696], [5696]]), \
             mock.patch("comtypes.client.GetActiveObject", side_effect=OSError(22, "not in ROT", None, -2147221021)), \
             mock.patch("comtypes.client.CreateObject", return_value=self.sw) as co:
            got, how = sw_native.connect(visible=True)
        self.assertIs(got, self.sw)
        self.assertEqual(how, "attach")
        co.assert_called_once()
        self.assertTrue(self.sw.Visible)

    def test_no_process_before_is_create(self):
        self.sw.pid = 2222
        with mock.patch.object(sw_native, "load_typelib", return_value=_fake_typelib()), \
             mock.patch.object(sw_native, "running_sldworks_pids", side_effect=[[], [2222]]), \
             mock.patch("comtypes.client.GetActiveObject", side_effect=OSError(22, "not in ROT", None, -2147221021)), \
             mock.patch("comtypes.client.CreateObject", return_value=self.sw) as co:
            got, how = sw_native.connect(visible=False)
        self.assertIs(got, self.sw)
        self.assertEqual(how, "create")
        co.assert_called_once()
        self.assertFalse(self.sw.Visible)

    def test_preexisting_process_disappearing_is_create(self):
        self.sw.pid = 7777
        with mock.patch.object(sw_native, "load_typelib", return_value=_fake_typelib()), \
             mock.patch.object(sw_native, "running_sldworks_pids", side_effect=[[5696], [7777]]), \
             mock.patch("comtypes.client.GetActiveObject", side_effect=OSError(22, "not in ROT", None, -2147221021)), \
             mock.patch("comtypes.client.CreateObject", return_value=self.sw):
            _got, how = sw_native.connect(visible=True)
        self.assertEqual(how, "create")


class RunningSldworksPidsTests(unittest.TestCase):
    CSV = ('"SLDWORKS.exe","5696","Console","1","1,234,567 K"\r\n'
           '"sldworks.exe","42","Console","1","10 K"\r\n'
           '"notepad.exe","99","Console","1","1 K"\r\n'
           'INFO: No tasks are running which match the specified criteria.\r\n')

    def test_parses_csv_and_filters_other_images(self):
        with mock.patch("subprocess.check_output", return_value=self.CSV) as co:
            pids = sw_native.running_sldworks_pids()
        self.assertEqual(pids, [42, 5696])
        args = co.call_args[0][0]
        self.assertEqual(args[0], "tasklist")
        self.assertIn("IMAGENAME eq SLDWORKS.exe", args)

    def test_tasklist_failure_returns_empty_list(self):
        with mock.patch("subprocess.check_output", side_effect=subprocess.CalledProcessError(1, "tasklist")):
            self.assertEqual(sw_native.running_sldworks_pids(), [])


if __name__ == "__main__":
    unittest.main()
