# ruff: noqa: E402  # QT_QPA_PLATFORM must be set before PySide6 imports.
"""REVIEW-20261204-003：字段级原位编辑（v1.1.36r 定向返修）。

覆盖：点击动作/参数/备注只在字段矩形上打开编辑器；整行继续由轻量委托绘制，
行高、列边界和行尾齿轮/删除按钮在进入/退出编辑前后完全一致；写回目标行、
一次编辑一次撤销、运行锁生效；纯滚动零新建整行控件。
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
    QStyleOptionComboBox,
    QStyleOptionViewItem,
)

from fukua_rpa.commands import command_code  # noqa: E402
from tests.qt_test_support import QtCallbackGuardMixin, create_test_window  # noqa: E402


class InlineFieldEditorTests(QtCallbackGuardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _window(self):
        # REVIEW-20261205-001：必须把真实用例传给 create_test_window，让
        # addCleanup 真正登记 hotkey/QMessageBox 三个全局 patch 的停止回调；
        # 默认临时目录由 create_test_window 创建并登记清理，避免残留目录。
        window = create_test_window(self)
        self.addCleanup(window.close)
        return window

    def _build(self, rows=None, show_notes=True):
        window = self._window()
        task_list = window.task_list
        task_list.clear()
        rows = rows or [
            {"type": 1.0, "value": f"{i},{i}", "step_note": f"note-{i}"}
            for i in range(3)
        ]
        for data in rows:
            window.add_row(
                data,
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
        rects = delegate.preview_rects(option, fields)
        return index, delegate, fields, option, rects

    @staticmethod
    def _rect_tuple(rect):
        return (rect.x(), rect.y(), rect.width(), rect.height())

    def _layout_signature(self, task_list, row):
        index, _delegate, _fields, _option, rects = self._geometry(task_list, row)
        return {
            "row_height": task_list.visualRect(index).height(),
            "columns": {
                name: self._rect_tuple(rect)
                for name, rect in rects["columns"].items()
            },
            "actions": [
                (key, self._rect_tuple(rect)) for key, rect in rects["actions"]
            ],
        }

    def _settle(self):
        self.app.processEvents()
        self.app.processEvents()

    def test_all_fields_open_in_place_with_identical_row_geometry(self):
        for field in ("type", "value", "note"):
            with self.subTest(field=field):
                window, task_list = self._build()
                item = task_list.item(1)
                before = self._layout_signature(task_list, 1)
                editor = task_list.activate_row(item, field)
                self.assertIsNotNone(editor)
                self.assertEqual(editor.objectName(), f"inline{field.capitalize()}Editor")
                self.assertTrue(editor.hasFocus())
                self.assertIsNone(task_list.itemWidget(item))
                _idx, _delegate, _fields, _option, rects = self._geometry(task_list, 1)
                self.assertEqual(editor.geometry(), rects["columns"][field])
                self.assertEqual(self._layout_signature(task_list, 1), before)
                if field == "type":
                    editor.setCurrentIndex(1)
                elif field == "value":
                    # 保持坐标语义，避免动作数量随数据变化而改变列宽
                    QTest.keyClicks(editor, "2,2")
                else:
                    QTest.keyClicks(editor, "X")
                QTest.keyClick(editor, Qt.Key_Return)
                self._settle()
                self.assertIsNone(task_list.itemWidget(item))
                self.assertEqual(self._layout_signature(task_list, 1), before)

    def test_note_first_click_writes_back_with_one_undo(self):
        window, task_list = self._build(
            [{"type": 1.0, "value": "1,1", "step_note": "Original note"}]
        )
        index, delegate, _fields, option, rects = self._geometry(task_list, 0)
        pos = rects["columns"]["note"].center()
        self.assertEqual(
            delegate.hit_test(pos, option, index), ("field", "note", "")
        )
        before_undo = len(window.undo_stack)
        QTest.mouseClick(task_list.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        self._settle()
        editor = delegate.active_field_editor()
        self.assertEqual(editor.objectName(), "inlineNoteEditor")
        self.assertEqual(editor.text(), "Original note")
        QTest.keyClicks(editor, "Changed note")
        QTest.keyClick(editor, Qt.Key_Return)
        self._settle()
        self.assertEqual(window.snapshot_tasks()[0]["step_note"], "Changed note")
        self.assertEqual(len(window.undo_stack), before_undo + 1)
        self.assertIsNone(task_list.itemWidget(task_list.item(0)))
        window.undo_task_change()
        self._settle()
        self.assertEqual(window.snapshot_tasks()[0]["step_note"], "Original note")

    def test_value_and_type_edits_target_the_clicked_row(self):
        window, task_list = self._build()
        before = window.snapshot_tasks()
        editor = task_list.activate_row(task_list.item(1), "value")
        QTest.keyClicks(editor, "999,888")
        QTest.keyClick(editor, Qt.Key_Return)
        self._settle()
        after_value = window.snapshot_tasks()
        self.assertEqual(after_value[1]["value"], "999,888")
        self.assertEqual(after_value[0], before[0])
        self.assertEqual(after_value[2], before[2])

        editor = task_list.activate_row(task_list.item(2), "type")
        target_index = (editor.currentIndex() + 1) % editor.count()
        target_name = editor.itemText(target_index)
        editor.setCurrentIndex(target_index)
        QTest.keyClick(editor, Qt.Key_Return)
        self._settle()
        after_type = window.snapshot_tasks()
        self.assertEqual(after_type[2]["type"], command_code(target_name))
        self.assertEqual(after_type[1], after_value[1])

    def test_type_first_mouse_click_keeps_editor_after_event_loops(self):
        """真实鼠标首击动作字段后编辑器必须持续可用（DEFECT-20261204-003）。

        QTest.mouseClick 走的是 TaskList.mousePressEvent/mouseReleaseEvent 的真实
        命中路径；推进多个事件循环复现冻结包上 popup FocusOut 关闭链。
        """
        window, task_list = self._build()
        before = self._layout_signature(task_list, 1)
        snapshot = window.snapshot_tasks()
        _idx, delegate, _fields, _option, rects = self._geometry(task_list, 1)
        pos = rects["columns"]["type"].center()

        QTest.mouseClick(task_list.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
        for _ in range(6):
            self.app.processEvents()

        editor = delegate.active_field_editor()
        self.assertIsNotNone(editor)
        self.assertEqual(editor.objectName(), "inlineTypeEditor")
        self.assertTrue(editor.isVisible())
        self.assertIsNone(task_list.itemWidget(task_list.item(1)))
        self.assertEqual(self._layout_signature(task_list, 1), before)

        target_name = editor.itemText(1)
        editor.setCurrentIndex(1)
        QTest.keyClick(editor, Qt.Key_Return)
        self._settle()
        after = window.snapshot_tasks()
        self.assertEqual(after[1]["type"], command_code(target_name))
        self.assertEqual(after[0], snapshot[0])
        self.assertEqual(after[2], snapshot[2])
        self.assertIsNone(task_list.itemWidget(task_list.item(1)))
        self.assertEqual(self._layout_signature(task_list, 1), before)

    def test_type_arrow_keeps_popup_and_mouse_activation_commits_once(self):
        """REVIEW-20261204-004：箭头下拉的 FocusOut 不得关闭编辑器。

        offscreen 的 QTest 无法把鼠标事件投递到 QComboBox popup 的项视图，
        因此选项点击用 combo 在真实鼠标选型时发出的 activated 信号等价驱动；
        真实桌面纯鼠标链路由 archive/rework-type-mouse-20261204 的探针覆盖。
        """
        window, task_list = self._build()
        before_layout = self._layout_signature(task_list, 1)
        snapshot = window.snapshot_tasks()
        before_undo = len(window.undo_stack)
        _idx, delegate, _fields, _option, rects = self._geometry(task_list, 1)

        QTest.mouseClick(
            task_list.viewport(),
            Qt.LeftButton,
            Qt.NoModifier,
            rects["columns"]["type"].center(),
        )
        self._settle()
        editor = delegate.active_field_editor()
        self.assertIsNotNone(editor)
        self.assertEqual(editor.objectName(), "inlineTypeEditor")

        target_index = 1
        target_name = editor.itemText(target_index)
        style_option = QStyleOptionComboBox()
        style_option.initFrom(editor)
        style_option.rect = editor.rect()
        style_option.currentText = editor.currentText()
        style_option.editable = editor.isEditable()
        style_option.frame = editor.hasFrame()
        arrow_rect = editor.style().subControlRect(
            QStyle.CC_ComboBox, style_option, QStyle.SC_ComboBoxArrow, editor
        )
        QTest.mouseClick(editor, Qt.LeftButton, Qt.NoModifier, arrow_rect.center())
        for _ in range(6):
            self.app.processEvents()

        self.assertIs(delegate.active_field_editor(), editor)
        self.assertTrue(editor.view().isVisible())
        self.assertEqual(self._layout_signature(task_list, 1), before_layout)

        # 真实鼠标点选项会先选中项再触发 activated；这里等价设置并发出信号。
        editor.setCurrentIndex(target_index)
        editor.activated.emit(target_index)
        self._settle()
        after = window.snapshot_tasks()
        self.assertEqual(after[1]["type"], command_code(target_name))
        self.assertEqual(after[0], snapshot[0])
        self.assertEqual(after[2], snapshot[2])
        self.assertEqual(len(window.undo_stack), before_undo + 1)
        self.assertIsNone(delegate.active_field_editor())
        self.assertIsNone(task_list.itemWidget(task_list.item(1)))
        self.assertEqual(self._layout_signature(task_list, 1), before_layout)

        window.undo_task_change()
        self._settle()
        self.assertEqual(window.snapshot_tasks()[1]["type"], snapshot[1]["type"])

    def test_type_closed_arrow_keys_preselect_without_commit(self):
        """DEFECT-20261205-002：关闭态 ↓/↑ 只预选，Return 提交、Esc 取消。"""
        window, task_list = self._build(
            [{"type": 1.0, "value": f"{i},{i}"} for i in range(3)]
        )
        snapshot = window.snapshot_tasks()
        before_undo = len(window.undo_stack)
        _idx, delegate, _fields, _option, rects = self._geometry(task_list, 1)
        QTest.mouseClick(
            task_list.viewport(),
            Qt.LeftButton,
            Qt.NoModifier,
            rects["columns"]["type"].center(),
        )
        self._settle()
        editor = delegate.active_field_editor()
        self.assertIsNotNone(editor)
        self.assertFalse(editor.view().isVisible())
        start_index = editor.currentIndex()

        QTest.keyClick(editor, Qt.Key_Down)
        self._settle()
        self.assertEqual(editor.currentIndex(), start_index + 1)
        self.assertTrue(editor.isVisible())
        self.assertFalse(editor.view().isVisible())
        self.assertEqual(window.snapshot_tasks(), snapshot)
        self.assertEqual(len(window.undo_stack), before_undo)

        QTest.keyClick(editor, Qt.Key_Up)
        self._settle()
        self.assertEqual(editor.currentIndex(), start_index)
        self.assertEqual(window.snapshot_tasks(), snapshot)
        self.assertEqual(len(window.undo_stack), before_undo)

        # 预选后 Return 提交一次。
        QTest.keyClick(editor, Qt.Key_Down)
        selected_name = editor.currentText()
        QTest.keyClick(editor, Qt.Key_Return)
        self._settle()
        self.assertIsNone(delegate.active_field_editor())
        after = window.snapshot_tasks()
        self.assertEqual(after[1]["type"], command_code(selected_name))
        self.assertEqual(after[0], snapshot[0])
        self.assertEqual(after[2], snapshot[2])
        self.assertEqual(len(window.undo_stack), before_undo + 1)

        # 新编辑器：↓ 预选后 Esc 取消，不写回、不增撤销。
        _idx, _delegate, _fields, _option, rects = self._geometry(task_list, 1)
        QTest.mouseClick(
            task_list.viewport(),
            Qt.LeftButton,
            Qt.NoModifier,
            rects["columns"]["type"].center(),
        )
        self._settle()
        editor = delegate.active_field_editor()
        self.assertIsNotNone(editor)
        QTest.keyClick(editor, Qt.Key_Down)
        self._settle()
        QTest.keyClick(editor, Qt.Key_Escape)
        self._settle()
        self.assertIsNone(delegate.active_field_editor())
        self.assertEqual(window.snapshot_tasks(), after)
        self.assertEqual(len(window.undo_stack), before_undo + 1)

    def test_runtime_lock_blocks_inline_editing(self):
        window, task_list = self._build()
        before = window.snapshot_tasks()
        window.set_runtime_editing_locked_state(True)
        self.assertIsNone(task_list.activate_row(task_list.item(0), "value"))
        _idx, delegate, _fields, option, rects = self._geometry(task_list, 0)
        QTest.mouseClick(
            task_list.viewport(), Qt.LeftButton, Qt.NoModifier,
            rects["columns"]["note"].center(),
        )
        self._settle()
        self.assertIsNone(delegate.active_field_editor())
        self.assertIsNone(task_list.itemWidget(task_list.item(0)))
        window.set_runtime_editing_locked_state(False)
        self.assertEqual(window.snapshot_tasks(), before)

    def test_inline_editor_follows_scroll_and_writes_original_step(self):
        window, task_list = self._build(
            [
                {"type": 1.0, "value": f"{i},{i}", "step_note": f"note-{i}"}
                for i in range(95)
            ]
        )
        before = window.snapshot_tasks()
        editor = task_list.activate_row(task_list.item(1), "value")
        for _ in range(3):
            pos = QPointF(task_list.viewport().rect().center())
            wheel = QWheelEvent(
                pos, pos, QPoint(0, 0), QPoint(0, -120),
                Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
            )
            QApplication.sendEvent(task_list.viewport(), wheel)
            self.app.processEvents()
        _idx, _delegate, _fields, _option, rects = self._geometry(task_list, 1)
        self.assertEqual(editor.geometry(), rects["columns"]["value"])
        QTest.keyClicks(editor, "777,777")
        QTest.keyClick(editor, Qt.Key_Return)
        self._settle()
        after = window.snapshot_tasks()
        self.assertEqual(after[1]["value"], "777,777")
        self.assertEqual(after[0], before[0])
        self.assertEqual(after[2], before[2])

    def test_scrolling_with_inline_editor_stays_lightweight(self):
        window, task_list = self._build(
            [
                {
                    "type": 1.0,
                    "value": f"{i},{i}",
                    "step_note": f"note-{i}",
                }
                for i in range(95)
            ]
        )
        editor = task_list.activate_row(task_list.item(1), "value")
        self.assertIsNotNone(editor)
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
        self.assertEqual(creates["n"], 0)
        self.assertIsNone(task_list.itemWidget(task_list.item(1)))
        QTest.keyClick(editor, Qt.Key_Escape)
        self._settle()


if __name__ == "__main__":
    unittest.main()
