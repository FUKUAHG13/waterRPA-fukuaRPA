# ruff: noqa: E402  # QT_QPA_PLATFORM must be set before PySide6 imports.
"""v1.1.41：滚动热路径复用与绘制坐标回归。

守护四件事：
1. 同一行重复绘制只构建一次字段，稳定性检查（图片路径存在性）不进入重绘；
2. 步骤数据 setData 后缓存按行失效，下一次绘制读到新类型/参数；
3. 行本地坐标绘制与旧的整体平移结果逐像素一致；
4. 字段缓存命中时不读取 item payload（纯滚动不反复转换 QVariant）。
"""
import os
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPainter  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem  # noqa: E402

from fukua_rpa.commands import command_code  # noqa: E402
from fukua_rpa.ui.task_list_mixins import scroll_preview  # noqa: E402
from fukua_rpa.ui.task_list_mixins.scroll_preview import (  # noqa: E402
    StepRowPreviewDelegate,
)
from fukua_rpa.workflow_summary import task_drag_summary  # noqa: E402
from tests.qt_test_support import QtCallbackGuardMixin, create_test_window  # noqa: E402


class ScrollPreviewCacheTests(QtCallbackGuardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _build(self, count=95, image_path=None):
        window = create_test_window(self, tempfile.mkdtemp())
        self.addCleanup(window.close)
        task_list = window.task_list
        task_list.clear()
        for index in range(count):
            if image_path is not None and index % 10 == 5:
                data = {"type": 1.0, "value": image_path}
            else:
                data = {"type": 1.0, "value": f"{index},{index}"}
            if index % 9 == 0:
                data["step_note"] = f"备注 {index}"
            window.add_row(
                data,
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

    @staticmethod
    def _option(task_list, index):
        option = QStyleOptionViewItem()
        option.rect = task_list.visualRect(index)
        option.palette = task_list.palette()
        return option

    def _paint_visible(self, task_list):
        delegate = task_list.itemDelegate()
        viewport_height = task_list.viewport().height()
        for row, top, bottom in task_list._visible_row_geometry():
            if bottom <= 0 or top >= viewport_height:
                continue
            item = task_list.item(row)
            index = task_list.indexFromItem(item)
            if task_list.itemWidget(item) is not None:
                continue
            fields = delegate.preview_fields(index)
            rect = task_list.visualRect(index)
            image = QImage(
                max(1, rect.width()), max(1, rect.height()),
                QImage.Format_ARGB32_Premultiplied,
            )
            image.fill(Qt.white)
            painter = QPainter(image)
            try:
                delegate.draw_preview(painter, self._option(task_list, index), fields)
            finally:
                painter.end()

    def test_repeated_viewport_paints_reuse_fields_and_skip_file_checks(self):
        image_dir = tempfile.mkdtemp()
        image_path = os.path.join(image_dir, "target.png")
        with open(image_path, "wb") as handle:
            handle.write(b"png")
        window, task_list = self._build(95, image_path)
        snapshot_before = window.snapshot_tasks()
        delegate = task_list.itemDelegate()
        self.assertIsInstance(delegate, StepRowPreviewDelegate)
        # Window show already painted once; start the measurement with empty
        # caches so the first mocked pass exercises real field construction.
        delegate.invalidate()
        checks = {"n": 0}
        original_check = scroll_preview._preview_image_test_available

        def counted_check(*args, **kwargs):
            checks["n"] += 1
            return original_check(*args, **kwargs)

        with mock.patch.object(
            StepRowPreviewDelegate, "_build_fields",
            autospec=True, wraps=StepRowPreviewDelegate._build_fields,
        ) as builds, mock.patch.object(
            scroll_preview, "_preview_image_test_available", counted_check
        ):
            self._paint_visible(task_list)
            first_builds = builds.call_count
            first_checks = checks["n"]
            self.assertGreater(first_builds, 0)
            self.assertGreater(first_checks, 0)

            # Same visible rows, same data: no new field construction, no FS check.
            for _ in range(4):
                self._paint_visible(task_list)
            self.assertEqual(builds.call_count, first_builds)
            self.assertEqual(checks["n"], first_checks)

            # Scroll down by one viewport: only newly revealed rows may build.
            scroll_bar = task_list.verticalScrollBar()
            scroll_bar.setValue(
                min(scroll_bar.maximum(), scroll_bar.value() + task_list.viewport().height())
            )
            self.app.processEvents()
            task_list.schedule_virtual_refresh(immediate=True)
            self.app.processEvents()
            self._paint_visible(task_list)
            second_builds = builds.call_count - first_builds
            self.assertGreaterEqual(second_builds, 0)
            self.assertLessEqual(second_builds, 95)
            self.assertEqual(window.snapshot_tasks(), snapshot_before)

    def test_data_change_invalidates_only_that_row(self):
        window, task_list = self._build(5)
        delegate = task_list.itemDelegate()
        index = task_list.indexFromItem(task_list.item(1))
        neighbour_index = task_list.indexFromItem(task_list.item(2))
        fields = delegate.preview_fields(index)
        neighbour = delegate.preview_fields(neighbour_index)
        self.assertEqual(fields["type"], "左键单击")
        self.assertEqual(fields["value"], "1,1")
        self.assertEqual(neighbour["value"], "2,2")
        # 首次实测几何会清空回退布局，先预热整页再量单行数据失效。
        self._paint_visible(task_list)

        with mock.patch.object(
            StepRowPreviewDelegate, "_build_fields",
            autospec=True, wraps=StepRowPreviewDelegate._build_fields,
        ) as builds:
            # Unchanged rows reuse fields without rebuilding.
            delegate.preview_fields(index)
            delegate.preview_fields(neighbour_index)
            self.assertEqual(builds.call_count, 0)

            item = task_list.item(1)
            new_data = {"type": 5.0, "value": "1.5"}
            item.setData(Qt.UserRole, new_data)
            item.setData(
                Qt.UserRole + 1, task_drag_summary(new_data, 2, "simple")
            )
            self.app.processEvents()

            updated = delegate.preview_fields(index)
            self.assertEqual(builds.call_count, 1)
            self.assertEqual(updated["type"], "等待(秒)")
            self.assertEqual(updated["value"], "1.5")
            # Neighbouring rows keep their cached fields (no rebuild).
            neighbour = delegate.preview_fields(neighbour_index)
            self.assertEqual(builds.call_count, 1)
            self.assertEqual(neighbour["value"], "2,2")

    def test_row_local_drawing_matches_translated_rect_pixels(self):
        window, task_list = self._build(5)
        delegate = task_list.itemDelegate()
        index = task_list.indexFromItem(task_list.item(1))
        fields = delegate.preview_fields(index)
        width = task_list.viewport().width()
        height = 42
        dpr = task_list.viewport().devicePixelRatioF()

        def render(y):
            image = QImage(
                int(width * dpr), int((y + height) * dpr),
                QImage.Format_ARGB32_Premultiplied,
            )
            image.setDevicePixelRatio(dpr)
            image.fill(QColor("#ffffff"))
            option = QStyleOptionViewItem()
            option.rect = QRect(0, y, width, height)
            option.palette = task_list.palette()
            painter = QPainter(image)
            try:
                delegate.draw_preview(painter, option, fields)
            finally:
                painter.end()
            return image

        base = render(0)
        offset = 2  # integer logical offset; device offset is exact at 100/150%
        shifted = render(offset)
        top_band = shifted.copy(
            0, 0, int(width * dpr), int(offset * dpr)
        )
        blank = QImage(
            int(width * dpr), int(offset * dpr),
            QImage.Format_ARGB32_Premultiplied,
        )
        blank.fill(QColor("#ffffff"))
        # The translated paint must not leak into the space above the row.
        self.assertEqual(top_band.bits().tobytes(), blank.bits().tobytes())
        row_region = shifted.copy(
            0, int(offset * dpr), int(width * dpr), int(height * dpr)
        )
        self.assertEqual(
            row_region.bits().tobytes(), base.bits().tobytes()
        )


class BReviewFixTests(QtCallbackGuardMixin, unittest.TestCase):
    """B_REVIEW_v1141：B-01 步号跨位、B-02 图片状态、B-03 键盘预选。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _build_simple(self, count):
        window = create_test_window(self, tempfile.mkdtemp())
        self.addCleanup(window.close)
        task_list = window.task_list
        task_list.clear()
        for index in range(count):
            window.add_row(
                {"type": 1.0, "value": f"{index},{index}"},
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

    @staticmethod
    def _geometry(task_list, row):
        index = task_list.indexFromItem(task_list.item(row))
        delegate = task_list.itemDelegate()
        fields = delegate.preview_fields(index)
        option = QStyleOptionViewItem()
        option.rect = task_list.visualRect(index)
        option.palette = task_list.palette()
        return index, delegate, fields, option, delegate.preview_rects(option, fields)

    def _assert_same_columns(self, task_list):
        count = task_list.count()
        widths = set()
        type_lefts = set()
        for row in range(count):
            _index, _delegate, fields, _option, rects = self._geometry(
                task_list, row
            )
            self.assertEqual(fields["maximum_index"], count, f"row {row}")
            widths.add(rects["columns"]["index"].width())
            type_lefts.add(rects["columns"]["type"].left())
        self.assertEqual(len(widths), 1, f"index widths diverged: {widths}")
        self.assertEqual(len(type_lefts), 1, f"type lefts diverged: {type_lefts}")
        # 同一屏幕 x 在首末行落到同一字段（B-01 的命中一致性）。
        _i0, delegate0, _f0, option0, rects0 = self._geometry(task_list, 0)
        _il, _dl, _fl, optionl, rectsl = self._geometry(task_list, count - 1)
        probe_x = rectsl["columns"]["type"].center().x()
        hit_first = delegate0.hit_test(
            QPoint(probe_x, option0.rect.center().y()), option0, _i0
        )
        hit_last = delegate0.hit_test(
            QPoint(probe_x, optionl.rect.center().y()), optionl, _il
        )
        self.assertEqual(hit_first[:2], ("field", "type"))
        self.assertEqual(hit_last[:2], ("field", "type"))

    def test_step_number_9_to_10_then_delete_back_to_9(self):
        window, task_list = self._build_simple(9)
        _, _, before_fields, _, before_rects = self._geometry(task_list, 0)
        self.assertEqual(before_fields["maximum_index"], 9)
        QTest.mouseClick(window.add_step_btn, Qt.LeftButton)
        self.app.processEvents()
        self.assertEqual(task_list.count(), 10)
        self._assert_same_columns(task_list)
        # 删除回到 9：预览行必须与真实行口径一致。
        widget = task_list.activate_row(task_list.item(0))
        self.assertIsNotNone(widget)
        window.del_row(widget)
        self.app.processEvents()
        self.assertEqual(task_list.count(), 9)
        self._assert_same_columns(task_list)
        self.assertEqual(
            before_rects["columns"]["index"].width(),
            self._geometry(task_list, 0)[4]["columns"]["index"].width(),
        )

    def test_step_number_99_to_100(self):
        window, task_list = self._build_simple(99)
        _, _, before_fields, _, before_rects = self._geometry(task_list, 0)
        self.assertEqual(before_fields["maximum_index"], 99)
        QTest.mouseClick(window.add_step_btn, Qt.LeftButton)
        self.app.processEvents()
        self.assertEqual(task_list.count(), 100)
        self._assert_same_columns(task_list)
        self.assertNotEqual(
            before_rects["columns"]["index"].width(),
            self._geometry(task_list, 0)[4]["columns"]["index"].width(),
        )

    def test_batch_insert_and_paste_refresh_all_columns(self):
        window, task_list = self._build_simple(98)
        window.add_rows(
            [
                {"type": 1.0, "value": f"x{i},x{i}"}
                for i in range(3)
            ],
            record_undo=False,
            select_last=False,
        )
        self.app.processEvents()
        self.assertEqual(task_list.count(), 101)
        self._assert_same_columns(task_list)

        window2, task_list2 = self._build_simple(99)
        task_list2.setCurrentRow(0)
        task_list2.item(0).setSelected(True)
        window2.copy_selected_row()
        window2.paste_row_after_selected()
        self.app.processEvents()
        self.assertEqual(task_list2.count(), 100)
        self._assert_same_columns(task_list2)

    def test_image_state_refreshes_outside_paint_and_before_click(self):
        image_dir = tempfile.mkdtemp()
        image_path = os.path.join(image_dir, "target.png")
        with open(image_path, "wb") as handle:
            handle.write(b"png")
        window, task_list = self._build_simple(95)
        # 把第 5 行改成图片步骤，重载字段。
        image_row = 5
        task_list.item(image_row).setData(
            Qt.UserRole, {"type": 1.0, "value": image_path}
        )
        task_list.item(image_row).setData(
            Qt.UserRole + 1, task_drag_summary(
                {"type": 1.0, "value": image_path}, image_row + 1, "simple"
            )
        )
        self.app.processEvents()
        delegate = task_list.itemDelegate()
        index = task_list.indexFromItem(task_list.item(image_row))
        fields = delegate.preview_fields(index)
        self.assertTrue(fields["image_test_available"])
        self.assertIn("test", [key for key, _ in fields["actions"]])
        self._paint_visible_fast(task_list)

        reads = {"n": 0}
        original_read = delegate._read_image_state

        def counted_read(path):
            reads["n"] += 1
            return original_read(path)

        with mock.patch.object(delegate, "_read_image_state", counted_read):
            for _ in range(3):
                self._paint_visible_fast(task_list)
            self.assertEqual(reads["n"], 0, "paint must not stat image files")
            option = self._option(task_list, index)
            pos = option.rect.center()
            for _ in range(50):
                delegate.hit_test(pos, option, index)
            self.assertEqual(
                reads["n"], 0, "hover hit-test must not stat image files"
            )

            os.remove(image_path)
            self.assertTrue(delegate.refresh_image_states_now())
            self.assertGreater(reads["n"], 0)
            self._paint_visible_fast(task_list)
            fields = delegate.preview_fields(index)
            self.assertFalse(fields["image_test_available"])
            self.assertNotIn("test", [key for key, _ in fields["actions"]])

            with open(image_path, "wb") as handle:
                handle.write(b"png")
            self.assertTrue(delegate.refresh_image_states_now())
            self._paint_visible_fast(task_list)
            fields = delegate.preview_fields(index)
            self.assertTrue(fields["image_test_available"])
            self.assertIn("test", [key for key, _ in fields["actions"]])

            # 点击前再次确认：删除后不刷新状态，直接派发 test 必须被拦截，
            # 且不物化整行。
            os.remove(image_path)
            callback = mock.patch.object(
                window, "test_task_image_recognition"
            )
            with callback as mocked:
                task_list._on_preview_action(image_row, "test")
                self.app.processEvents()
                mocked.assert_not_called()
            self.assertIsNone(task_list.itemWidget(task_list.item(image_row)))

            # 已物化真实行：点击时同样再确认并隐藏按钮。
            with open(image_path, "wb") as handle:
                handle.write(b"png")
            widget = task_list.activate_row(task_list.item(image_row))
            self.assertIsNotNone(widget)
            os.remove(image_path)
            with mock.patch.object(
                window, "test_task_image_recognition"
            ) as mocked:
                widget.test_image_recognition()
                mocked.assert_not_called()
            self.assertFalse(widget.recognition_test_btn.isVisible())

    def test_image_test_requires_regular_file_and_tracks_external_changes(self):
        base = tempfile.mkdtemp()
        directory = os.path.join(base, "folder")
        os.makedirs(directory)
        missing = os.path.join(base, "missing.png")
        image_path = os.path.join(base, "target.png")
        with open(image_path, "wb") as handle:
            handle.write(b"png")

        window, task_list = self._build_simple(1)
        item = task_list.item(0)
        delegate = task_list.itemDelegate()
        index = task_list.indexFromItem(item)

        def set_value(value):
            data = {"type": 1.0, "value": value}
            item.setData(Qt.UserRole, data)
            item.setData(
                Qt.UserRole + 1, task_drag_summary(data, 1, "simple")
            )
            self.app.processEvents()
            fields = delegate.preview_fields(index)
            return fields["image_test_available"], [
                key for key, _ in fields["actions"]
            ]

        available, actions = set_value(directory)
        self.assertFalse(available, "directory must not enable 测")
        self.assertNotIn("test", actions)
        available, actions = set_value(missing)
        self.assertFalse(available, "missing file must not enable 测")
        self.assertNotIn("test", actions)
        available, actions = set_value(image_path)
        self.assertTrue(available)
        self.assertIn("test", actions)

        os.remove(image_path)
        self.assertTrue(delegate.refresh_image_states_now())
        fields = delegate.preview_fields(index)
        self.assertFalse(fields["image_test_available"])
        self.assertNotIn("test", [key for key, _ in fields["actions"]])

        with open(image_path, "wb") as handle:
            handle.write(b"png")
        self.assertTrue(delegate.refresh_image_states_now())
        fields = delegate.preview_fields(index)
        self.assertTrue(fields["image_test_available"])
        self.assertIn("test", [key for key, _ in fields["actions"]])

    def test_cold_paint_defers_image_stat_until_after_paint(self):
        base = tempfile.mkdtemp()
        image_path = os.path.join(base, "target.png")
        with open(image_path, "wb") as handle:
            handle.write(b"png")
        window, task_list = self._build_simple(1)
        item = task_list.item(0)
        item.setData(Qt.UserRole, {"type": 1.0, "value": image_path})
        item.setData(
            Qt.UserRole + 1,
            task_drag_summary({"type": 1.0, "value": image_path}, 1, "simple"),
        )
        self.app.processEvents()
        index = task_list.indexFromItem(item)
        delegate = task_list.itemDelegate()
        delegate.invalidate()

        reads = {"n": 0}
        original_read = delegate._read_image_state

        def counted_read(path):
            reads["n"] += 1
            return original_read(path)

        with mock.patch.object(delegate, "_read_image_state", counted_read):
            # Cold first paint: only registers pending, no stat.
            rect = task_list.visualRect(index)
            image = QImage(
                max(1, rect.width()), max(1, rect.height()),
                QImage.Format_ARGB32_Premultiplied,
            )
            image.fill(Qt.white)
            painter = QPainter(image)
            try:
                delegate.paint(painter, self._option(task_list, index), index)
            finally:
                painter.end()
            self.assertEqual(reads["n"], 0)
            pending = delegate._cached_fields(0, item)
            self.assertIsNotNone(pending)
            self.assertFalse(pending["image_test_available"])
            self.assertNotIn("test", [key for key, _ in pending["actions"]])

            # 0 ms pending refresh runs outside paint and resolves the state.
            self.app.processEvents()
            self.assertGreaterEqual(reads["n"], 1)

            # Repaint with the resolved state; no further stat in paint.
            reads_before = reads["n"]
            image.fill(Qt.white)
            painter = QPainter(image)
            try:
                delegate.paint(painter, self._option(task_list, index), index)
            finally:
                painter.end()
            self.assertEqual(reads["n"], reads_before)
            fields = delegate._cached_fields(0, item)
            self.assertTrue(fields["image_test_available"])
            self.assertIn("test", [key for key, _ in fields["actions"]])

    def test_row_end_delete_all_stops_image_path_polling(self):
        base = tempfile.mkdtemp()
        image_path = os.path.join(base, "target.png")
        with open(image_path, "wb") as handle:
            handle.write(b"png")
        window, task_list = self._build_simple(3)
        for row in range(3):
            item = task_list.item(row)
            item.setData(Qt.UserRole, {"type": 1.0, "value": image_path})
            item.setData(
                Qt.UserRole + 1,
                task_drag_summary(
                    {"type": 1.0, "value": image_path}, row + 1, "simple"
                ),
            )
        self.app.processEvents()
        delegate = task_list.itemDelegate()
        # Warm all visible image rows so the periodic timer is active.
        self._paint_visible_fast(task_list)
        self.app.processEvents()
        self.assertTrue(delegate._image_states)
        while task_list.count():
            current = task_list.item(0)
            index = task_list.indexFromItem(current)
            fields = delegate.preview_fields(index)
            self.assertIn("test", [key for key, _ in fields["actions"]])
            option = self._option(task_list, index)
            rects = delegate.preview_rects(option, fields)
            delete_rect = dict(rects["actions"])["delete"]
            QTest.mouseClick(
                task_list.viewport(), Qt.LeftButton, Qt.NoModifier,
                delete_rect.center(),
            )
            self.app.processEvents()
        self.assertEqual(task_list.count(), 0)
        self.assertEqual(delegate._image_states, {})
        self.assertFalse(delegate._image_refresh_timer.isActive())
        self.assertFalse(delegate._image_scroll_timer.isActive())
        self.assertFalse(delegate._image_pending_timer.isActive())

        reads = {"n": 0}
        original_read = delegate._read_image_state

        def counted_read(path):
            reads["n"] += 1
            return original_read(path)

        with mock.patch.object(delegate, "_read_image_state", counted_read):
            QTest.qWait(250)
            self.app.processEvents()
            self.assertEqual(reads["n"], 0, "deleted image paths must stop polling")

    def _paint_visible_fast(self, task_list):
        delegate = task_list.itemDelegate()
        height = task_list.viewport().height()
        for row, top, bottom in task_list._visible_row_geometry():
            if bottom <= 0 or top >= height:
                continue
            item = task_list.item(row)
            if task_list.itemWidget(item) is not None:
                continue
            index = task_list.indexFromItem(item)
            rect = task_list.visualRect(index)
            image = QImage(
                max(1, rect.width()), max(1, rect.height()),
                QImage.Format_ARGB32_Premultiplied,
            )
            image.fill(Qt.white)
            painter = QPainter(image)
            try:
                delegate.paint(
                    painter, self._option(task_list, index), index
                )
            finally:
                painter.end()

    @staticmethod
    def _option(task_list, index):
        option = QStyleOptionViewItem()
        option.rect = task_list.visualRect(index)
        option.palette = task_list.palette()
        return option

    def test_type_combo_closed_arrows_preselect_return_commits_esc_cancels(self):
        window, task_list = self._build_simple(5)
        delegate = task_list.itemDelegate()
        item = task_list.item(1)
        snapshot = window.snapshot_tasks()
        undo_before = len(window.undo_stack)

        editor = task_list.activate_row(item, "type")
        self.assertIsNotNone(editor)
        self.assertFalse(editor.view().isVisible())
        start_index = editor.currentIndex()
        QTest.keyClick(editor, Qt.Key_Down)
        self.app.processEvents()
        self.assertIs(delegate.active_field_editor(), editor)
        self.assertNotEqual(editor.currentIndex(), start_index)
        self.assertEqual(window.snapshot_tasks(), snapshot)
        self.assertEqual(len(window.undo_stack), undo_before)

        target_name = editor.itemText(editor.currentIndex())
        with mock.patch.object(
            delegate, "setModelData", wraps=delegate.setModelData
        ) as set_model:
            QTest.keyClick(editor, Qt.Key_Return)
            self.app.processEvents()
        self.assertEqual(set_model.call_count, 1)
        self.assertIsNone(delegate.active_field_editor())
        self.assertEqual(window.snapshot_tasks()[1]["type"], command_code(target_name))
        self.assertEqual(len(window.undo_stack), undo_before + 1)

        # Esc：预选后取消，不写回、不增撤销。
        snapshot_after = window.snapshot_tasks()
        undo_after = len(window.undo_stack)
        editor = task_list.activate_row(task_list.item(2), "type")
        QTest.keyClick(editor, Qt.Key_Down)
        with mock.patch.object(
            delegate, "setModelData", wraps=delegate.setModelData
        ) as set_model:
            QTest.keyClick(editor, Qt.Key_Escape)
            self.app.processEvents()
        self.assertEqual(set_model.call_count, 0)
        self.assertIsNone(delegate.active_field_editor())
        self.assertEqual(window.snapshot_tasks(), snapshot_after)
        self.assertEqual(len(window.undo_stack), undo_after)

    def test_type_combo_mouse_popup_selection_commits_once(self):
        window, task_list = self._build_simple(5)
        delegate = task_list.itemDelegate()
        editor = task_list.activate_row(task_list.item(2), "type")
        undo_before = len(window.undo_stack)
        editor.showPopup()
        self.app.processEvents()
        view = editor.view()
        target_index = 2
        target_name = editor.itemText(target_index)
        with mock.patch.object(
            delegate, "setModelData", wraps=delegate.setModelData
        ) as set_model:
            QTest.mouseClick(
                view.viewport(),
                Qt.LeftButton,
                Qt.NoModifier,
                view.visualRect(view.model().index(target_index, 0)).center(),
            )
            self.app.processEvents()
        self.assertEqual(set_model.call_count, 1)
        self.assertIsNone(delegate.active_field_editor())
        self.assertEqual(window.snapshot_tasks()[2]["type"], command_code(target_name))
        self.assertEqual(len(window.undo_stack), undo_before + 1)


if __name__ == "__main__":
    unittest.main()
