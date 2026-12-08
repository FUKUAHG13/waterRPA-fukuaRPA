# ruff: noqa: E402  # QT_QPA_PLATFORM must be set before PySide6 imports.
"""REVIEW-20261204-001 FR-NOTE-20261204-001：轻量行备注恢复。

覆盖：开启「显示步骤备注」后滚动中备注可见且几何与真实行一致；第一次点击
备注区经主窗口真实 Qt 事件聚焦当前行备注输入框；关闭显示不删除已保存备注；
纯滚轮、拖动滑块与松手仍新建 0 个行控件。
"""
import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QStyle,
    QStyleOptionSlider,
    QStyleOptionViewItem,
)

from tests.qt_test_support import QtCallbackGuardMixin, create_test_window  # noqa: E402


class LightweightNoteTests(QtCallbackGuardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _window(self):
        # REVIEW-20261205-001：真实用例承载 addCleanup，确保三个全局 patch
        # 在用例结束后恢复；临时目录使用 create_test_window 的默认登记清理。
        window = create_test_window(self)
        self.addCleanup(window.close)
        return window

    def _build(self, count=95, data=None, show_notes=True):
        window = self._window()
        task_list = window.task_list
        task_list.clear()
        rows = data if data is not None else [
            {"type": 1.0, "value": f"{index},{index}", "step_note": f"备注-{index}"}
            for index in range(count)
        ]
        for item_data in rows:
            window.add_row(
                item_data,
                record_undo=False,
                select=False,
                materialize=False,
                update_indexes=False,
            )
        window.update_indexes()
        window.workflow_editor.set_show_step_notes(show_notes)
        window.resize(1100, 760)
        window.show()
        self.app.processEvents()
        task_list.schedule_virtual_refresh(immediate=True)
        self.app.processEvents()
        return window, task_list

    def _geometry(self, task_list, row):
        index = task_list.indexFromItem(task_list.item(row))
        delegate = task_list.itemDelegate()
        fields = delegate.preview_fields(index)
        option = QStyleOptionViewItem()
        option.rect = task_list.visualRect(index)
        option.palette = task_list.palette()
        return index, delegate, fields, option

    def test_note_column_matches_real_row_ratio(self):
        window, task_list = self._build(2, [{"type": 1.0, "value": "1,1", "step_note": "甲"}])
        index, delegate, fields, option = self._geometry(task_list, 0)
        self.assertTrue(fields["show_note"])
        self.assertEqual(fields["note"], "甲")
        cols = delegate.preview_rects(option, fields)["columns"]
        note = cols["note"]
        self.assertGreater(note.width(), 0)
        # 与真实行同源：value 固定 max(180, 42% body 宽)，note 占剩余
        body = delegate.preview_rects(option, fields)["body"]
        expected_value = max(180, int(body.width() * 0.42))
        self.assertEqual(cols["value"].width(), expected_value)
        self.assertGreaterEqual(note.width(), 0)

    def test_note_hidden_col_has_zero_width(self):
        window, task_list = self._build(
            2, [{"type": 1.0, "value": "1,1", "step_note": "甲"}], show_notes=False
        )
        index, delegate, fields, option = self._geometry(task_list, 0)
        self.assertFalse(fields["show_note"])
        cols = delegate.preview_rects(option, fields)["columns"]
        self.assertEqual(cols["note"].width(), 0)
        for name in ("type", "value"):
            hit = delegate.hit_test(cols[name].center(), option, index)
            self.assertNotEqual(hit[1] if hit else None, "note")

    def test_note_visible_during_wheel_and_zero_creates(self):
        window, task_list = self._build()
        before = window.snapshot_tasks()
        undo_depth = len(window.undo_stack)
        creates = {"n": 0}
        original = window.restore_row_widget

        def counted(item, data):
            creates["n"] += 1
            return original(item, data)

        with mock.patch.object(window, "restore_row_widget", counted):
            for _ in range(12):
                pos = QPointF(task_list.viewport().rect().center())
                wheel = QWheelEvent(
                    pos, pos, QPoint(0, 0), QPoint(0, -120),
                    Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
                )
                QApplication.sendEvent(task_list.viewport(), wheel)
                self.app.processEvents()
                task_list.refresh_virtual_widgets()
                index, delegate, fields, option = self._geometry(task_list, 0)
                self.assertTrue(fields["show_note"])
                self.assertGreater(
                    delegate.preview_rects(option, fields)["columns"]["note"].width(), 0
                )
        self.assertEqual(creates["n"], 0)
        self.assertEqual(window.snapshot_tasks(), before)
        self.assertEqual(len(window.undo_stack), undo_depth)

    def test_first_click_on_note_focuses_input(self):
        window, task_list = self._build(
            1, [{"type": 1.0, "value": "1,1", "step_note": "复核备注"}]
        )
        index, delegate, fields, option = self._geometry(task_list, 0)
        note_rect = delegate.preview_rects(option, fields)["columns"]["note"]
        pos = note_rect.center()
        hit = delegate.hit_test(pos, option, index)
        self.assertEqual(hit, ("field", "note", ""))
        action_rects = delegate.preview_rects(option, fields)["actions"]
        QTest.mouseClick(task_list.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        self.app.processEvents()
        # FR-INLINE-20261204-003：首击只开备注字段的原位编辑器，整行保持轻量。
        editor = task_list.itemDelegate().active_field_editor()
        self.assertIsNotNone(editor)
        self.assertEqual(editor.objectName(), "inlineNoteEditor")
        self.assertTrue(editor.hasFocus())
        self.assertEqual(editor.text(), "复核备注")
        self.assertEqual(editor.geometry(), note_rect)
        self.assertIsNone(task_list.itemWidget(task_list.item(0)))
        self.assertEqual(
            delegate.preview_rects(option, fields)["actions"], action_rects
        )

    def test_hiding_notes_keeps_saved_data(self):
        data = {"type": 1.0, "value": "1,1", "step_note": "保留内容"}
        window, task_list = self._build(1, [data], show_notes=True)
        window.workflow_editor.set_show_step_notes(False)
        self.app.processEvents()
        task_list.schedule_virtual_refresh(immediate=True)
        self.app.processEvents()
        self.assertEqual(window.snapshot_tasks()[0].get("step_note"), "保留内容")
        index, delegate, fields, option = self._geometry(task_list, 0)
        self.assertFalse(fields["show_note"])
        self.assertEqual(delegate.preview_rects(option, fields)["columns"]["note"].width(), 0)

    def test_slider_drag_and_release_still_zero_creates(self):
        window, task_list = self._build()
        creates = {"n": 0}
        original = window.restore_row_widget

        def counted(item, data):
            creates["n"] += 1
            return original(item, data)

        sb = task_list.verticalScrollBar()
        opt = QStyleOptionSlider()
        sb.initStyleOption(opt)
        center = sb.style().subControlRect(
            QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, sb
        ).center()
        groove = sb.rect()
        with mock.patch.object(window, "restore_row_widget", counted):
            QTest.mousePress(sb, Qt.LeftButton, Qt.NoModifier, center)
            self.app.processEvents()
            for fraction in (0.2, 0.5, 0.8, 1.0):
                value = int(sb.minimum() + fraction * (sb.maximum() - sb.minimum()))
                QTest.mouseMove(sb, QPoint(center.x(), center.y()))
                sb.setValue(value)
                self.app.processEvents()
            QTest.mouseRelease(
                sb, Qt.LeftButton, Qt.NoModifier,
                QPoint(center.x(), groove.bottom() - 2),
            )
            self.app.processEvents()
            for _ in range(12):
                self.app.processEvents()
                task_list.refresh_virtual_widgets()
        self.assertEqual(creates["n"], 0)


if __name__ == "__main__":
    unittest.main()
