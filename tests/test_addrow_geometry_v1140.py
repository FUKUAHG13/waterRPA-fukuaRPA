"""新增步骤必须保持轻量委托的紧凑字段框，不得物化完整 TaskRow。"""
from __future__ import annotations

import contextlib
import shutil
import tempfile
import unittest

from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from fukua_rpa.task_model import task_data_defaults
from tests.qt_test_support import create_test_window


class DummyCase:
    def __init__(self):
        self.cleanups = []

    def addCleanup(self, func, *args, **kwargs):
        self.cleanups.append((func, args, kwargs))

    def run_cleanups(self):
        while self.cleanups:
            func, args, kwargs = self.cleanups.pop()
            with contextlib.suppress(Exception):
                func(*args, **kwargs)


class AddRowGeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.case = DummyCase()
        self.base_dir = tempfile.mkdtemp(prefix="addrow-geometry-test-")
        self.window = create_test_window(self.case, base_dir=self.base_dir, ensure_dialog=False)
        self.view = self.window.task_list
        tasks = []
        for _ in range(20):
            data = task_data_defaults()
            data.update({"type": 1.0, "value": ""})
            tasks.append(data)
        self.window.workflow_editor.add_rows(tasks, record_undo=False, select_last=False)

    def tearDown(self):
        self.case.run_cleanups()
        shutil.rmtree(self.base_dir, ignore_errors=True)

    def _preview(self, item):
        index = self.view.indexFromItem(item)
        option = QStyleOptionViewItem()
        option.rect = self.view.visualRect(index)
        option.palette = self.view.palette()
        delegate = self.view.itemDelegate()
        fields = delegate.preview_fields(index)
        rects = delegate.preview_rects(option, fields)

        def geom(rect):
            return [rect.left(), rect.top(), rect.width(), rect.height()]

        return {
            "body_height": rects["body"].height(),
            "type": geom(rects["columns"]["type"]),
            "value": geom(rects["columns"]["value"]),
        }

    def test_new_empty_step_stays_lightweight_and_same_geometry(self):
        neighbor = self.view.item(self.view.count() - 1)
        neighbor_geom = self._preview(neighbor)

        new_item = self.window.add_row()
        self.app.processEvents()
        new_geom = self._preview(new_item)

        self.assertIsNone(self.view.itemWidget(new_item))
        self.assertEqual(neighbor_geom["body_height"], new_geom["body_height"])
        self.assertEqual(neighbor_geom["type"][2:], new_geom["type"][2:])
        self.assertEqual(neighbor_geom["value"][2:], new_geom["value"][2:])

    def test_click_elsewhere_does_not_change_new_row_geometry(self):
        new_item = self.window.add_row()
        self.app.processEvents()
        before = self._preview(new_item)

        unmark = getattr(self.view, "unmark_row_active", None)
        if callable(unmark):
            unmark(new_item)
        self.view.refresh_virtual_widgets()
        self.app.processEvents()
        after = self._preview(new_item)

        self.assertIsNone(self.view.itemWidget(new_item))
        self.assertEqual(before, after)

    def test_explicit_materialized_insertion_still_supported(self):
        data = task_data_defaults()
        item = self.window.add_row(data, materialize=True, record_undo=False, select=False)
        self.app.processEvents()
        self.assertIsNotNone(self.view.itemWidget(item))


if __name__ == "__main__":
    unittest.main()
