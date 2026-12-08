# ruff: noqa: E402  # QT_QPA_PLATFORM must be set before importing PySide6.
"""REVIEW-20261204-005：v1.1.33 步骤行外观恢复的结构化字段与几何回归。"""
import os
import shutil
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QRect, QSize, Qt  # noqa: E402
from PySide6.QtGui import (  # noqa: E402
    QColor,
    QFontMetrics,
    QImage,
    QPainter,
    QPalette,
)
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QListWidget,
    QListWidgetItem,
    QStyle,
    QStyleOptionViewItem,
)

from fukua_rpa.ui import task_row_metrics  # noqa: E402
from fukua_rpa.ui.task_list_mixins.scroll_preview import (  # noqa: E402
    StepRowPreviewDelegate,
    _field_box_rect,
    _visual_colors,
)
from fukua_rpa.ui.task_row_icons import action_icon  # noqa: E402
from fukua_rpa.workflow_summary import task_drag_summary  # noqa: E402
from tests.qt_test_support import (  # noqa: E402
    QtCallbackGuardMixin,
    create_test_window,
)


class RowAppearanceRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _view_with_step(self, data):
        view = QListWidget()
        view.resize(1000, task_row_metrics.BASE_ROW_HEIGHT * 3)
        item = QListWidgetItem()
        item.setSizeHint(QSize(0, task_row_metrics.BASE_ROW_HEIGHT))
        item.setData(Qt.UserRole, data)
        item.setData(
            Qt.UserRole + 1,
            task_drag_summary(data, 1, "simple"),
        )
        view.addItem(item)
        delegate = StepRowPreviewDelegate(view)
        view.setItemDelegate(delegate)
        return view, item, delegate

    def test_compact_single_source_row_height(self):
        self.assertEqual(task_row_metrics.BASE_ROW_HEIGHT, 42)
        self.assertEqual(task_row_metrics.MIN_ROW_HEIGHT, 42)

    def test_empty_value_uses_placeholder_not_summary_separator(self):
        view, item, delegate = self._view_with_step({"type": 1.0, "value": ""})
        fields = delegate.preview_fields(view.indexFromItem(item))
        self.assertEqual(fields["type"], "左键单击")
        self.assertEqual(fields["value"], "")
        self.assertEqual(
            fields["value_placeholder"],
            "输入图片路径 或 屏幕坐标，如：960,540",
        )
        self.assertNotIn("|", fields["value"])
        self.assertEqual(view.itemWidget(item), None)

    def test_structured_type_and_value_are_separate(self):
        data = {"type": 5.0, "value": "1.5"}
        view, item, delegate = self._view_with_step(data)
        fields = delegate.preview_fields(view.indexFromItem(item))
        self.assertEqual(fields["type"], "等待(秒)")
        self.assertEqual(fields["value"], "1.5")

    def test_field_boxes_and_hit_test_share_editor_geometry(self):
        view, item, delegate = self._view_with_step({"type": 1.0, "value": ""})
        option = QStyleOptionViewItem()
        option.rect = view.visualRect(view.indexFromItem(item))
        option.palette = view.palette()
        fields = delegate.preview_fields(view.indexFromItem(item))
        rects = delegate.preview_rects(option, fields)

        type_box = _field_box_rect(rects["columns"]["type"])
        value_box = _field_box_rect(rects["columns"]["value"])
        self.assertEqual(type_box.height(), 30)
        self.assertEqual(value_box.height(), 30)
        self.assertEqual(
            delegate.hit_test(type_box.center(), option, view.indexFromItem(item)),
            ("field", "type", ""),
        )
        self.assertEqual(
            delegate.hit_test(value_box.center(), option, view.indexFromItem(item)),
            ("field", "value", ""),
        )

    def test_action_buttons_follow_current_action_capability(self):
        view, item, delegate = self._view_with_step({"type": 1.0, "value": "960,540"})
        fields = delegate.preview_fields(view.indexFromItem(item))
        keys = [key for key, _label in fields["actions"]]
        self.assertIn("file", keys)
        self.assertIn("template", keys)
        self.assertIn("pick", keys)
        self.assertNotIn("test", keys)
        self.assertEqual(keys[-2:], ["config", "delete"])

    def test_recognition_test_button_requires_a_target(self):
        empty_view, empty_item, empty_delegate = self._view_with_step(
            {"type": 1.0, "value": ""}
        )
        empty_keys = [
            key for key, _label in empty_delegate.preview_fields(
                empty_view.indexFromItem(empty_item)
            )["actions"]
        ]
        self.assertNotIn("test", empty_keys)

        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = os.path.join(temp_dir, "target.png")
            with open(image_path, "wb") as handle:
                handle.write(b"png")
            image_view, image_item, image_delegate = self._view_with_step(
                {"type": 1.0, "value": image_path}
            )
            image_keys = [
                key for key, _label in image_delegate.preview_fields(
                    image_view.indexFromItem(image_item)
                )["actions"]
            ]
            self.assertIn("test", image_keys)

            missing_view, missing_item, missing_delegate = self._view_with_step(
                {"type": 1.0, "value": os.path.join(temp_dir, "missing.png")}
            )
            missing_keys = [
                key for key, _label in missing_delegate.preview_fields(
                    missing_view.indexFromItem(missing_item)
                )["actions"]
            ]
            self.assertNotIn("test", missing_keys)

    def test_light_and_dark_visual_tokens(self):
        light = QPalette()
        light.setColor(QPalette.Base, QColor("#FFFFFF"))
        light_tokens = _visual_colors(light)
        self.assertFalse(light_tokens["dark"])
        self.assertEqual(light_tokens["row_border"].name(), "#d7dce3")
        self.assertEqual(light_tokens["selected_border"].name(), "#3b82f6")

        dark = QPalette()
        dark.setColor(QPalette.Base, QColor("#1B1F27"))
        dark_tokens = _visual_colors(dark)
        self.assertTrue(dark_tokens["dark"])
        self.assertEqual(dark_tokens["row_bg"].name(), "#1b1f27")
        self.assertEqual(dark_tokens["selected_border"].name(), "#5c9aff")

    def _render_first_row(self):
        view, item, delegate = self._view_with_step({"type": 1.0, "value": ""})
        option = QStyleOptionViewItem()
        option.rect = QRect(0, 0, 1000, task_row_metrics.BASE_ROW_HEIGHT)
        option.palette = QApplication.instance().palette()
        image = QImage(option.rect.size(), QImage.Format_ARGB32)
        image.fill(Qt.white)
        fields = delegate.preview_fields(view.indexFromItem(item))
        rects = delegate.preview_rects(option, fields)
        painter = QPainter(image)
        try:
            delegate.draw_preview(painter, option, fields)
        finally:
            painter.end()
        return image, rects

    def test_action_box_has_no_extra_down_arrow(self):
        image, rects = self._render_first_row()
        type_box = _field_box_rect(rects["columns"]["type"])
        blue_pixels = 0
        for y in range(type_box.top() + 4, type_box.bottom() - 3):
            for x in range(type_box.right() - 20, type_box.right() - 3):
                color = image.pixelColor(x, y)
                if color.blue() - color.red() > 30:
                    blue_pixels += 1
        self.assertEqual(blue_pixels, 0)

    def test_tonal_text_button_has_rounded_frame(self):
        image, rects = self._render_first_row()
        button_rect = dict(rects["actions"])["template"]
        box = button_rect.adjusted(0, 1, 0, -1)
        border = image.pixelColor(box.center().x(), box.top())
        self.assertGreater(border.blue() - border.red(), 20)


class ScaledRowGeometryTests(QtCallbackGuardMixin, unittest.TestCase):
    """REVIEW-20261205-001：150% 预览与真实行同源几何，不再裁剪。

    B22/B23/B25/C01 实测目标：type/value 69、note 46、file/template/pick/config
    74×69、delete/test 45×46、行容器 79、item 85、索引 48×65（随行高）、
    timeline 112×69、value/note 宽度与行尾按钮 x 与真实行差 ≤5px。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _build(self, rows=None, scale=1.5):
        window = create_test_window(self)
        self.addCleanup(window.close)
        task_list = window.task_list
        task_list.clear()
        temp_dir = tempfile.mkdtemp(prefix="fukua-scale-")
        self.addCleanup(shutil.rmtree, temp_dir, True)
        image = os.path.join(temp_dir, "target.png")
        with open(image, "wb") as handle:
            handle.write(b"png")
        if rows is None:
            rows = [
                {"type": 1.0, "value": image, "step_note": f"note-{index}"}
                for index in range(3)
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
        window.workflow_editor.set_show_step_notes(True)
        window.resize(1100, 760)
        window.show()
        self.app.processEvents()
        task_list.schedule_virtual_refresh(immediate=True)
        self.app.processEvents()
        window.window_performance_controller.apply_ui_scale(scale)
        self.app.processEvents()
        return window, task_list, image

    def _option(self, task_list, index):
        option = QStyleOptionViewItem()
        option.rect = task_list.visualRect(index)
        option.palette = task_list.palette()
        return option

    def test_real_row_and_item_height_fit_scaled_controls(self):
        window, task_list, _image = self._build()
        self.assertAlmostEqual(task_list._virtual_scale, 1.5)
        self.assertEqual(task_list._virtual_row_height, 79)
        self.assertEqual(task_list._virtual_item_height, 85)
        self.assertEqual(task_list._virtual_min_row_height, 63)
        self.assertEqual(task_list._virtual_group_header_height, 48)

        item = task_list.item(0)
        task_list.mark_row_active(item)
        row = window.ensure_task_item_widget(item)
        self.app.processEvents()
        self.assertGreaterEqual(
            row.height(), row.layout.minimumSize().height()
        )
        self.assertLessEqual(row.height(), task_list.visualRect(
            task_list.indexFromItem(item)
        ).height())
        # 真实控件高度不再被 63px 行高裁剪。
        self.assertEqual(row.type_combo.height(), 69)
        self.assertGreaterEqual(row.value_input.height(), 69)
        self.assertEqual(row.note_display.minimumHeight(), 46)
        self.assertEqual((row.file_btn.width(), row.file_btn.height()), (74, 69))
        self.assertEqual((row.cfg_btn.width(), row.cfg_btn.height()), (74, 69))
        self.assertEqual((row.del_btn.width(), row.del_btn.height()), (45, 46))
        self.assertTrue(row.recognition_test_btn.isVisible())
        self.assertEqual(
            (row.recognition_test_btn.width(),
             row.recognition_test_btn.height()),
            (45, 46),
        )
        for button in (row.type_combo, row.file_btn, row.del_btn):
            region = button.visibleRegion().boundingRect()
            self.assertEqual(region.height(), button.height())
            self.assertEqual(region.width(), button.width())

    def test_preview_geometry_matches_scaled_real_targets(self):
        _window, task_list, _image = self._build()
        index = task_list.indexFromItem(task_list.item(1))
        self.assertIsNone(task_list.itemWidget(task_list.item(1)))
        delegate = task_list.itemDelegate()
        fields = delegate.preview_fields(index)
        self.assertIn(("test", "测"), fields["actions"])
        option = self._option(task_list, index)
        rects = delegate.preview_rects(option, fields)
        row_metrics = delegate._row_metrics()

        def box_height(name):
            return _field_box_rect(
                rects["columns"][name], row_metrics.field_box_height
            ).height()

        self.assertEqual(box_height("type"), 69)
        self.assertEqual(box_height("value"), 69)
        note_box = _field_box_rect(
            rects["columns"]["note"], row_metrics.note_box_height
        )
        self.assertEqual(note_box.height(), 46)

        actions = dict(rects["actions"])
        for key in ("file", "template", "pick", "config"):
            self.assertEqual(
                (actions[key].width(), actions[key].height()), (74, 69)
            )
        for key in ("delete", "test"):
            self.assertEqual(
                (actions[key].width(), actions[key].height()), (45, 46)
            )
        self.assertGreaterEqual(rects["columns"]["index"].width(), 48)

        # 预览与 B22/B23/C01 实测真实控件差 <= 5px。
        real_item = task_list.item(0)
        window = task_list.window()
        task_list.mark_row_active(real_item)
        real_row = window.ensure_task_item_widget(real_item)
        self.app.processEvents()
        self.assertEqual(
            rects["columns"]["index"].width(),
            real_row.index_label.sizeHint().width(),
        )
        self.assertLessEqual(
            abs(rects["index_label"].height() - real_row.index_label.height()),
            5,
        )
        self.assertLessEqual(abs(box_height("type") - real_row.type_combo.height()), 5)
        self.assertLessEqual(
            abs(actions["file"].height() - real_row.file_btn.height()), 5
        )
        self.assertLessEqual(
            abs(actions["delete"].height() - real_row.del_btn.height()), 5
        )
        # REWORK-20261205-001-PREVIEW-VALUE-WIDTH：参数/备注列宽与行尾按钮 x
        # 必须与真实行一致（此前 value 268 vs 463、按钮 x 偏 10–25）。
        self.assertLessEqual(
            abs(rects["columns"]["value"].width()
                - real_row.value_input.width()),
            5,
        )
        self.assertLessEqual(
            abs(rects["columns"]["note"].width()
                - real_row.note_display.width()),
            5,
        )
        for key, button in (
            ("file", real_row.file_btn),
            ("template", real_row.template_capture_btn),
            ("test", real_row.recognition_test_btn),
            ("pick", real_row.pick_btn),
            ("config", real_row.cfg_btn),
            ("delete", real_row.del_btn),
        ):
            self.assertLessEqual(abs(actions[key].x() - button.x()), 5)
            self.assertLessEqual(abs(actions[key].width() - button.width()), 5)

    def test_timeline_button_and_columns_match_scaled_real(self):
        """REWORK-20261205-001-TIMELINE-BUTTON：输入时序行 150% 几何回归。"""
        _window, task_list, _image = self._build(
            rows=[
                {
                    "type": 29.0,
                    "value": "",
                    "input_events": [{"kind": "key", "key": "a"}],
                    "step_note": "时序备注",
                },
                {
                    "type": 29.0,
                    "value": "",
                    "input_events": [{"kind": "key", "key": "b"}],
                    "step_note": "时序备注2",
                },
            ]
        )
        index = task_list.indexFromItem(task_list.item(0))
        delegate = task_list.itemDelegate()
        fields = delegate.preview_fields(index)
        self.assertIn(("timeline", "录"), fields["actions"])
        option = self._option(task_list, index)
        rects = delegate.preview_rects(option, fields)
        actions = dict(rects["actions"])
        self.assertEqual(
            (actions["timeline"].width(), actions["timeline"].height()),
            (112, 69),
        )
        self.assertEqual(rects["columns"]["value"].width(), 463)
        self.assertEqual(rects["columns"]["note"].width(), 116)

        window = task_list.window()
        task_list.mark_row_active(task_list.item(0))
        real_row = window.ensure_task_item_widget(task_list.item(0))
        self.app.processEvents()
        self.assertEqual(
            actions["timeline"].width(), real_row.timeline_edit_btn.width()
        )
        self.assertLessEqual(
            abs(actions["timeline"].height()
                - real_row.timeline_edit_btn.height()),
            5,
        )
        self.assertLessEqual(
            abs(actions["timeline"].x() - real_row.timeline_edit_btn.x()), 5
        )
        self.assertLessEqual(
            abs(rects["columns"]["value"].width()
                - real_row.value_input.width()),
            5,
        )
        self.assertLessEqual(
            abs(rects["columns"]["note"].width()
                - real_row.note_display.width()),
            5,
        )

    def test_index_width_grows_9_to_10_and_99_to_100(self):
        _window, task_list, _image = self._build()
        delegate = task_list.itemDelegate()
        row_metrics = delegate._row_metrics()
        fm = QFontMetrics(task_list.font())
        width_9 = task_row_metrics.index_width(fm, 9, row_metrics)
        width_10 = task_row_metrics.index_width(fm, 10, row_metrics)
        width_99 = task_row_metrics.index_width(fm, 99, row_metrics)
        width_100 = task_row_metrics.index_width(fm, 100, row_metrics)
        self.assertGreaterEqual(width_10, width_9)
        self.assertGreaterEqual(width_100, width_99)
        self.assertGreaterEqual(width_9, 48)
        self.assertGreaterEqual(width_99, 48)

    def test_icons_stay_16px_and_centered_at_150(self):
        _window, task_list, _image = self._build()
        index = task_list.indexFromItem(task_list.item(1))
        delegate = task_list.itemDelegate()
        fields = delegate.preview_fields(index)
        rects = delegate.preview_rects(self._option(task_list, index), fields)
        actions = dict(rects["actions"])
        style = task_list.style()
        icon_size = style.pixelMetric(QStyle.PM_ButtonIconSize)
        self.assertEqual(icon_size, 16)
        for key in ("config", "delete"):
            icon = action_icon(style, key)
            _pixmap, logical_size = delegate._action_pixmap(icon, key, style)
            self.assertEqual(logical_size, 16)
            rect = actions[key]
            self.assertLess(logical_size, rect.width())
            x = rect.left() + (rect.width() - logical_size) // 2
            y = rect.top() + (rect.height() - logical_size) // 2
            self.assertEqual(x - rect.left(), (rect.width() - 16) // 2)
            self.assertEqual(y - rect.top(), (rect.height() - 16) // 2)


class MeasuredGeometryTests(QtCallbackGuardMixin, unittest.TestCase):
    """REVIEW-20261205-002：预览与真实行共用实测几何，覆盖 75%–180%。

    七档为标定档（A24/A28 实测目标），sweep 以 0.05 步进覆盖全段。
    """

    SCALES = (0.75, 1.0, 1.25, 1.5, 1.5625, 1.75, 1.8)
    EVENTS = [
        {"t": 0.0, "kind": "key", "key": "a", "action": "down"},
        {"t": 0.3, "kind": "key", "key": "a", "action": "up"},
    ]

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _window(self, scale):
        window = create_test_window(self)
        task_list = window.task_list
        task_list.clear()
        temp_dir = tempfile.mkdtemp(prefix="fukua-measured-")
        self.addCleanup(shutil.rmtree, temp_dir, True)
        image = os.path.join(temp_dir, "target.png")
        with open(image, "wb") as handle:
            handle.write(b"png")
        window.add_row({"type": 1.0, "value": image, "step_note": "备注"},
                       record_undo=False, select=False, materialize=False,
                       update_indexes=False)
        window.add_row({"type": 29.0, "value": "输入时序",
                        "input_events": list(self.EVENTS), "recorded_duration": 0.3,
                        "step_note": "时序备注"},
                       record_undo=False, select=False, materialize=False,
                       update_indexes=False)
        window.update_indexes()
        window.workflow_editor.set_show_step_notes(True)
        window.resize(1100, 760)
        window.show()
        self.app.processEvents()
        task_list.schedule_virtual_refresh(immediate=True)
        self.app.processEvents()
        window.window_performance_controller.apply_ui_scale(scale)
        self.app.processEvents()
        task_list.schedule_virtual_refresh(immediate=True)
        self.app.processEvents()
        return window, task_list

    def _rects(self, task_list, row):
        index = task_list.indexFromItem(task_list.item(row))
        delegate = task_list.itemDelegate()
        fields = delegate.preview_fields(index)
        option = QStyleOptionViewItem()
        option.rect = task_list.visualRect(index)
        option.palette = task_list.palette()
        return delegate, fields, delegate.preview_rects(option, fields)

    def _assert_scale(self, scale, tolerance=2):
        window, task_list = self._window(scale)
        try:
            self._check_scale(window, task_list, scale, tolerance)
        finally:
            window.close()
            # 关闭后立即冲刷 DeferredDelete，避免下一档 apply_ui_scale 的
            # 顶层窗口遍历碰到已删除的 C++ 对象。
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            self.app.processEvents()

    def _check_scale(self, window, task_list, scale, tolerance):
        delegate, _fields, image_rects = self._rects(task_list, 0)
        _delegate, _fields, timeline_rects = self._rects(task_list, 1)

        task_list.mark_row_active(task_list.item(0))
        image_row = window.ensure_task_item_widget(task_list.item(0))
        task_list.mark_row_active(task_list.item(1))
        timeline_row = window.ensure_task_item_widget(task_list.item(1))
        self.app.processEvents()

        rm = delegate._row_metrics()
        image_actions = dict(image_rects["actions"])
        timeline_actions = dict(timeline_rects["actions"])
        self.assertIn("timeline", timeline_actions)

        def close(first, second, label):
            self.assertLessEqual(
                abs(int(first) - int(second)), tolerance,
                f"{label} @ {scale}: {first} vs {second}",
            )

        close(_field_box_rect(image_rects["columns"]["type"],
                              rm.field_box_height).height(),
              image_row.type_combo.height(), "type box height")
        close(_field_box_rect(image_rects["columns"]["value"],
                              rm.field_box_height).height(),
              image_row.value_input.height(), "value box height")
        close(_field_box_rect(image_rects["columns"]["note"],
                              rm.note_box_height).height(),
              image_row.note_display.minimumHeight(), "note box height")
        close(image_rects["columns"]["value"].width(),
              image_row.value_input.width(), "value width")
        note_x = image_row.note_display.mapTo(
            task_list.viewport(), image_row.note_display.rect().topLeft()
        ).x()
        close(image_rects["columns"]["note"].left(), note_x, "note x")
        close(image_rects["index_label"].height(),
              image_row.index_label.height(), "index height")
        close(task_list._virtual_row_height, image_row.height(), "row height")
        close(task_list._virtual_item_height,
              task_list.visualRect(task_list.indexFromItem(
                  task_list.item(0))).height(), "item height")
        for key, widget in (("file", image_row.file_btn),
                            ("template", image_row.template_capture_btn),
                            ("test", image_row.recognition_test_btn),
                            ("pick", image_row.pick_btn),
                            ("config", image_row.cfg_btn),
                            ("delete", image_row.del_btn)):
            if key not in image_actions:
                continue
            close(image_actions[key].width(), widget.width(), f"{key} width")
            close(image_actions[key].height(), widget.height(), f"{key} height")
        close(timeline_actions["timeline"].width(),
              timeline_row.timeline_edit_btn.width(), "timeline width")
        close(timeline_actions["timeline"].height(),
              timeline_row.timeline_edit_btn.height(), "timeline height")
        self.assertNotEqual(
            (timeline_row.timeline_edit_btn.width(),
             timeline_row.timeline_edit_btn.height()),
            (640, 480),
        )

    def test_preview_matches_real_geometry_per_scale(self):
        for scale in self.SCALES:
            with self.subTest(scale=scale):
                self._assert_scale(scale)

    def test_preview_matches_real_geometry_sweep(self):
        for step in range(22):
            scale = round(0.75 + 0.05 * step, 4)
            with self.subTest(scale=scale):
                self._assert_scale(scale, tolerance=3)

    def test_geometry_probe_is_hygienic(self):
        window, task_list = self._window(1.5)
        item = task_list.item(0)
        before_hint = item.sizeHint()
        before_undo = len(window.undo_stack)
        first = task_list.row_geometry()
        self.assertIsNotNone(first)
        self.assertIsNone(task_list.itemWidget(item))
        self.assertEqual(item.sizeHint(), before_hint)
        self.assertEqual(len(window.undo_stack), before_undo)
        self.assertIs(task_list.row_geometry(), first)

    def test_geometry_probe_handles_single_visible_row(self):
        window = create_test_window(self)
        self.addCleanup(window.close)
        task_list = window.task_list
        task_list.clear()
        temp_dir = tempfile.mkdtemp(prefix="fukua-single-")
        self.addCleanup(shutil.rmtree, temp_dir, True)
        image = os.path.join(temp_dir, "target.png")
        with open(image, "wb") as handle:
            handle.write(b"png")
        window.add_row({"type": 1.0, "value": image, "step_note": "备注"},
                       record_undo=False, select=False, materialize=False,
                       update_indexes=False)
        window.update_indexes()
        window.workflow_editor.set_show_step_notes(True)
        window.resize(1100, 760)
        window.show()
        self.app.processEvents()
        window.window_performance_controller.apply_ui_scale(1.5)
        self.app.processEvents()
        task_list.schedule_virtual_refresh(immediate=True)
        self.app.processEvents()
        geometry = task_list.row_geometry()
        self.assertIsNotNone(geometry)
        self.assertIsNone(task_list.itemWidget(task_list.item(0)))


if __name__ == "__main__":
    unittest.main()
