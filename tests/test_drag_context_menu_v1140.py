# ruff: noqa: E402  # QT_QPA_PLATFORM must be set before PySide6 imports.
"""拖拽期轻量行外观与右键多选语义的定向回归。"""
import os
import unittest
from unittest import mock

if os.environ.get("FUKUA_TEST_NATIVE") != "1":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QItemSelectionModel  # noqa: E402
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem  # noqa: E402

from tests.qt_test_support import QtCallbackGuardMixin, create_test_window  # noqa: E402


class DragAndContextMenuTests(QtCallbackGuardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _build(self, count=5):
        window = create_test_window(self)
        task_list = window.task_list
        task_list.clear()
        for index in range(count):
            window.add_row(
                {"type": 1.0, "value": f"{index + 1},{index + 1}"},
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

    def _selected_rows(self, task_list):
        return sorted(
            task_list.row(item)
            for item in task_list.selectedItems()
            if task_list.row(item) >= 0
        )

    def _assert_header_disabled(self, menu, task_list):
        header_action = menu.actions()[0]
        self.assertFalse(header_action.isEnabled())
        selected = self._selected_rows(task_list)
        current = task_list.currentRow()
        header_action.trigger()
        self.app.processEvents()
        self.assertEqual(self._selected_rows(task_list), selected)
        self.assertEqual(task_list.currentRow(), current)
        for row in range(task_list.count()):
            self.assertIsNone(task_list.itemWidget(task_list.item(row)))
        return header_action

    def test_manual_drag_keeps_lightweight_rows_and_does_not_write_text(self):
        window, task_list = self._build()
        texts_before = [task_list.item(row).text() for row in range(task_list.count())]
        delegate = task_list.itemDelegate()
        ensure = mock.patch.object(
            window, "ensure_task_item_widget", wraps=window.ensure_task_item_widget
        )
        with ensure as ensure_widget:
            task_list._begin_manual_drag(2)
            self.assertTrue(task_list._drag_active)
            self.assertIn("正在移动", task_list.drag_source_badge.text())
            ensure_widget.assert_not_called()

        self.assertEqual(
            [task_list.item(row).text() for row in range(task_list.count())],
            texts_before,
        )
        for row in (0, 1, 2, 3, 4):
            item = task_list.item(row)
            self.assertIsNone(task_list.itemWidget(item))
            self.assertTrue(
                delegate.should_preview(task_list.indexFromItem(item)),
                f"第 {row + 1} 行在拖拽期应继续由轻量委托绘制",
            )

        task_list.cancel_manual_drag()
        self.assertFalse(task_list._drag_active)
        self.assertEqual(
            [task_list.item(row).text() for row in range(task_list.count())],
            texts_before,
        )

        pos = task_list.visualItemRect(task_list.item(2)).center()
        menu = window.workflow_editor.build_task_context_menu(pos)
        self._assert_header_disabled(menu, task_list)

    def test_right_click_selected_step_keeps_multiple_selection(self):
        window, task_list = self._build()
        task_list.item(1).setSelected(True)
        task_list.item(2).setSelected(True)
        task_list.setCurrentRow(1, QItemSelectionModel.NoUpdate)
        before = self._selected_rows(task_list)
        pos = task_list.visualItemRect(task_list.item(2)).center()

        ensure = mock.patch.object(
            window, "ensure_task_item_widget", wraps=window.ensure_task_item_widget
        )
        with ensure as ensure_widget:
            menu = window.workflow_editor.build_task_context_menu(pos)
            ensure_widget.assert_not_called()

        header_action = self._assert_header_disabled(menu, task_list)
        self.assertIn("已选 2 个步骤", header_action.text())
        self.assertEqual(self._selected_rows(task_list), before)
        self.assertIsNone(task_list.itemWidget(task_list.item(2)))

    def test_right_click_title_of_lightweight_group_selects_whole_group(self):
        window, task_list = self._build()
        advanced = window.settings_mode_combo.findData("advanced")
        window.settings_mode_combo.setCurrentIndex(advanced)
        for collapsed in (False, True):
            with self.subTest(collapsed=collapsed):
                group = {"id": "recorded", "name": "录制步骤", "collapsed": collapsed}
                window.restore_task_snapshot([
                    {"type": 1.0, "value": "1,1", "editor_groups": [group]},
                    {"type": 1.0, "value": "2,2", "editor_groups": [group]},
                ])
                self.app.processEvents()
                item = task_list.item(0)
                self.assertIsNone(task_list.itemWidget(item))
                index = task_list.indexFromItem(item)
                option = QStyleOptionViewItem()
                option.rect = task_list.visualRect(index)
                delegate = task_list.itemDelegate()
                header = delegate.preview_rects(option, delegate.preview_fields(index))["headers"][0]
                pos = header["layout"]["title"].center()
                self.assertFalse(header["layout"]["toggle"].contains(pos))
                left_hit = delegate.hit_test(pos, option, index)
                self.assertTrue(left_hit is None or left_hit[0] != "group")
                menu = window.workflow_editor.build_task_context_menu(pos)
                self._assert_header_disabled(menu, task_list)
                self.assertIn("删除整个分组", [action.text() for action in menu.actions()])
                self.assertEqual(self._selected_rows(task_list), [0, 1])
                self.assertIsNone(task_list.itemWidget(item))
                menu.close()
                menu.deleteLater()

    def test_right_click_unselected_step_replaces_selection(self):
        window, task_list = self._build()
        task_list.item(1).setSelected(True)
        task_list.item(2).setSelected(True)
        task_list.setCurrentRow(1, QItemSelectionModel.NoUpdate)
        pos = task_list.visualItemRect(task_list.item(4)).center()

        ensure = mock.patch.object(
            window, "ensure_task_item_widget", wraps=window.ensure_task_item_widget
        )
        with ensure as ensure_widget:
            menu = window.workflow_editor.build_task_context_menu(pos)
            ensure_widget.assert_not_called()

        self._assert_header_disabled(menu, task_list)
        self.assertEqual(self._selected_rows(task_list), [4])
        self.assertEqual(task_list.currentRow(), 4)
        self.assertIsNone(task_list.itemWidget(task_list.item(4)))
        self.assertIsNotNone(menu)


if __name__ == "__main__":
    unittest.main()
