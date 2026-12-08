# ruff: noqa: E402  # QT_QPA_PLATFORM must be set before PySide6 imports.
"""v1.1.34：主列表常态轻量绘制、真实入口命中与纯滚动零写入。"""
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QWheelEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem  # noqa: E402

from fukua_rpa.ui.task_row import TaskRow  # noqa: E402
from tests.qt_test_support import QtCallbackGuardMixin, create_test_window  # noqa: E402


class LightweightScrollTests(QtCallbackGuardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _window(self):
        # REVIEW-20261205-001：真实用例承载 addCleanup，确保三个全局 patch
        # 在用例结束后恢复；临时目录使用 create_test_window 的默认登记清理。
        window = create_test_window(self)
        self.addCleanup(window.close)
        return window

    def _build(self, count=95, data=None):
        window = self._window()
        task_list = window.task_list
        task_list.clear()
        rows = data if data is not None else [
            {"type": 1.0, "value": f"{index},{index}"} for index in range(count)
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
        window.resize(1100, 760)
        window.show()
        self.app.processEvents()
        task_list.schedule_virtual_refresh(immediate=True)
        self.app.processEvents()
        return window, task_list

    def _delegate_geometry(self, task_list, row):
        index = task_list.indexFromItem(task_list.item(row))
        delegate = task_list.itemDelegate()
        fields = delegate.preview_fields(index)
        option = QStyleOptionViewItem()
        option.rect = task_list.visualRect(index)
        option.palette = task_list.palette()
        return index, delegate, fields, option

    def _action_pos(self, task_list, row, key):
        index, delegate, fields, option = self._delegate_geometry(task_list, row)
        actions = dict(delegate.preview_rects(option, fields)["actions"])
        self.assertIn(key, actions, f"第 {row} 行未显示操作 {key}")
        hit = delegate.hit_test(actions[key].center(), option, index)
        self.assertEqual(hit[:2], ("action", key))
        return actions[key].center()

    def test_visible_rows_stay_lightweight_during_wheel(self):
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
        self.assertEqual(creates["n"], 0)
        self.assertEqual(window.snapshot_tasks(), before)
        self.assertEqual(len(window.undo_stack), undo_depth)
        delegate = task_list.itemDelegate()
        viewport_height = task_list.viewport().height()
        visible = [
            row for row, top, bottom in task_list._visible_row_geometry()
            if bottom > 0 and top < viewport_height
        ]
        self.assertGreater(len(visible), 0)
        for row in visible:
            item = task_list.item(row)
            self.assertIsNone(task_list.itemWidget(item))
            self.assertTrue(delegate.should_preview(task_list.indexFromItem(item)))

    def test_row_actions_dispatch_once_through_viewport(self):
        timeline_data = {
            "type": 29.0,
            "value": "",
            "input_events": [
                {"t": 0.0, "kind": "mouse", "button": "left",
                 "action": "down", "x": 1, "y": 1},
            ],
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = os.path.join(temp_dir, "image.png")
            with open(image_path, "wb") as handle:
                handle.write(b"png")
            cases = (
                ("file", {"type": 1.0, "value": image_path}, "select_file"),
                (
                    "template",
                    {"type": 1.0, "value": image_path},
                    "start_template_capture",
                ),
                (
                    "test",
                    {"type": 1.0, "value": image_path},
                    "test_image_recognition",
                ),
                ("pick", {"type": 1.0, "value": image_path}, "handle_pick_button"),
                ("config", {"type": 1.0, "value": "100,100"}, "open_custom_config"),
                ("timeline", timeline_data, "open_timeline_recording"),
            )
            for action, data, method_name in cases:
                with self.subTest(action=action):
                    window, task_list = self._build(1, [data])
                    pos = self._action_pos(task_list, 0, action)
                    with mock.patch.object(TaskRow, method_name, autospec=True) as callback:
                        QTest.mouseClick(
                            task_list.viewport(), Qt.LeftButton, Qt.NoModifier, pos
                        )
                        self.app.processEvents()
                    callback.assert_called_once()
                    self.assertIsNotNone(task_list.itemWidget(task_list.item(0)))

    def test_delete_action_dispatch_once_through_viewport(self):
        window, task_list = self._build(1, [{"type": 1.0, "value": "100,100"}])
        pos = self._action_pos(task_list, 0, "delete")
        with mock.patch.object(window, "del_row") as delete:
            QTest.mouseClick(task_list.viewport(), Qt.LeftButton, Qt.NoModifier, pos)
            self.app.processEvents()
        delete.assert_called_once()
        self.assertIsNotNone(task_list.itemWidget(task_list.item(0)))

    def test_group_toggle_dispatches_through_viewport(self):
        data = {
            "type": 1.0,
            "value": "0,0",
            "editor_groups": [
                {"id": "group-1", "name": "录制步骤", "collapsed": False},
            ],
        }
        window, task_list = self._build(1, [data])
        index, delegate, fields, option = self._delegate_geometry(task_list, 0)
        self.assertTrue(fields["headers"])
        toggle = delegate.preview_rects(option, fields)["headers"][0]["layout"]["toggle"]
        hit = delegate.hit_test(toggle.center(), option, index)
        self.assertEqual(hit[0], "group")
        with mock.patch.object(
            window.workflow_editor, "toggle_group_collapsed"
        ) as toggle_group:
            QTest.mouseClick(
                task_list.viewport(), Qt.LeftButton, Qt.NoModifier, toggle.center()
            )
            self.app.processEvents()
        toggle_group.assert_called_once_with("group-1")

        with mock.patch.object(
            window.workflow_editor, "toggle_group_collapsed"
        ) as locked_toggle:
            window.set_runtime_editing_locked_state(True)
            QTest.mouseClick(
                task_list.viewport(), Qt.LeftButton, Qt.NoModifier, toggle.center()
            )
            self.app.processEvents()
            window.set_runtime_editing_locked_state(False)
        locked_toggle.assert_not_called()

    def test_modified_click_keeps_selection_and_does_not_run_action(self):
        window, task_list = self._build(1, [{"type": 1.0, "value": "100,100"}])
        pos = self._action_pos(task_list, 0, "config")
        with mock.patch.object(TaskRow, "open_custom_config", autospec=True) as callback:
            QTest.mouseClick(
                task_list.viewport(), Qt.LeftButton, Qt.ControlModifier, pos
            )
            self.app.processEvents()
        callback.assert_not_called()
        self.assertTrue(task_list.item(0).isSelected())
        self.assertIsNone(task_list.itemWidget(task_list.item(0)))

    def test_parameter_hit_opens_in_place_editor_without_materializing(self):
        """FR-INLINE-20261204-003：参数点击只开字段编辑器，不挂载完整 TaskRow。"""
        window, task_list = self._build(5)
        item = task_list.item(1)
        index, delegate, fields, option = self._delegate_geometry(task_list, 1)
        rects = delegate.preview_rects(option, fields)
        value_rect = rects["columns"]["value"]
        hit = delegate.hit_test(value_rect.center(), option, index)
        self.assertEqual(hit[:2], ("field", "value"))
        editor = task_list.activate_row(item, "value")
        self.assertIsNotNone(editor)
        self.assertEqual(editor.objectName(), "inlineValueEditor")
        self.assertIs(QApplication.focusWidget(), editor)
        self.assertEqual(editor.geometry(), value_rect)
        self.assertIsNone(task_list.itemWidget(item))
        self.assertEqual(
            delegate.preview_rects(option, fields)["actions"], rects["actions"]
        )


if __name__ == "__main__":
    unittest.main()
