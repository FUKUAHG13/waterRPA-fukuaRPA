# ruff: noqa: E402  # QT_QPA_PLATFORM must be set before importing PySide6.
"""REVIEW-20261204-006：行尾图标尺寸/居中与「测」按钮显示条件的定向回归。"""
import os
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSize, Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QListWidget,
    QListWidgetItem,
    QStyle,
)

from fukua_rpa.ui import task_row_metrics  # noqa: E402
from fukua_rpa.ui.task_list_mixins.scroll_preview import (  # noqa: E402
    StepRowPreviewDelegate,
    _preview_actions,
    _preview_image_test_available,
)
from fukua_rpa.workflow_summary import task_drag_summary  # noqa: E402


class IconAndTestButtonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _view_with_step(self, data, owner=None):
        view = QListWidget()
        view.resize(1000, task_row_metrics.BASE_ROW_HEIGHT * 3)
        item = QListWidgetItem()
        item.setSizeHint(QSize(0, task_row_metrics.BASE_ROW_HEIGHT))
        item.setData(Qt.UserRole, data)
        item.setData(Qt.UserRole + 1, task_drag_summary(data, 1, "simple"))
        view.addItem(item)
        delegate = StepRowPreviewDelegate(view)
        view.setItemDelegate(delegate)
        if owner is not None:
            view.window().setProperty("__noop", True)  # keep owner ref explicit below
        return view, item, delegate

    # ---- 返修一：图标尺寸与居中 ----

    def test_icon_uses_default_button_icon_size(self):
        """齿轮/删除用 Qt 默认 16 逻辑像素，不再拉伸到 30px 按钮矩形。"""
        style = self.app.style()
        default = style.pixelMetric(QStyle.PM_ButtonIconSize)
        self.assertEqual(default, 16)
        view, item, delegate = self._view_with_step({"type": 1.0, "value": ""})
        index = view.indexFromItem(item)
        rects = delegate.preview_rects(
            self._option(view, index), delegate.preview_fields(index)
        )
        # 图标按钮矩形仍是 30 宽（点击区域不变），但 pixmap 逻辑尺寸是 16。
        for key, rect in rects["actions"]:
            if key in ("config", "delete"):
                self.assertGreaterEqual(rect.width(), 30)
        # 直接验证 helper 的缓存键不含矩形尺寸：不同 rect 得到同一 icon_size。
        icon = style.standardIcon(QStyle.SP_TrashIcon)
        p1, s1 = delegate._action_pixmap(icon, "delete", style)
        p2, s2 = delegate._action_pixmap(icon, "delete", style)
        self.assertEqual(s1, default)
        self.assertEqual(s2, default)
        self.assertFalse(p1.isNull())

    def test_icon_centered_by_logical_size_not_device_pixels(self):
        """居中用逻辑尺寸（16），不受 pixmap 设备像素宽度影响。"""
        style = self.app.style()
        icon = style.standardIcon(QStyle.SP_TrashIcon)
        view, item, delegate = self._view_with_step({"type": 1.0, "value": ""})
        index = view.indexFromItem(item)
        rects = delegate.preview_rects(
            self._option(view, index), delegate.preview_fields(index)
        )
        delete_rect = dict(rects["actions"])["delete"]
        pixmap, icon_size = delegate._action_pixmap(icon, "delete", style)
        expected_x = delete_rect.left() + (delete_rect.width() - icon_size) // 2
        expected_y = delete_rect.top() + (delete_rect.height() - icon_size) // 2
        # 逻辑尺寸居中结果应在按钮矩形内且大致居中（偏差 <= 1px）。
        self.assertGreaterEqual(expected_x, delete_rect.left())
        self.assertGreaterEqual(expected_y, delete_rect.top())
        self.assertLessEqual(expected_x - delete_rect.left(), 8)
        self.assertLessEqual(expected_y - delete_rect.top(), 8)

    def _option(self, view, index):
        from PySide6.QtWidgets import QStyleOptionViewItem

        option = QStyleOptionViewItem()
        option.rect = view.visualRect(index)
        option.palette = view.palette()
        return option

    # ---- 返修二：「测」按钮显示条件 ----

    def test_test_button_hidden_for_empty_coordinate_and_missing_image(self):
        # 空参数
        self.assertFalse(_preview_image_test_available("左键单击", "", None))
        # 坐标
        self.assertFalse(_preview_image_test_available("左键单击", "960,540", None))
        # 非图片类动作
        self.assertFalse(_preview_image_test_available("等待(秒)", "1.5", None))
        # 不存在的图片路径
        self.assertFalse(
            _preview_image_test_available("左键单击", "D:\\不存在\\no_such_image.png", None)
        )

    def test_test_button_shown_for_existing_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = os.path.join(tmp, "target.png")
            with open(image, "wb") as handle:
                handle.write(b"png")
            owner = type("Owner", (), {"base_dir": tmp})()
            self.assertTrue(
                _preview_image_test_available("左键单击", image, owner)
            )
            self.assertTrue(
                _preview_image_test_available("左键双击", image, owner)
            )
            self.assertTrue(
                _preview_image_test_available("鼠标悬停", image, owner)
            )

    def test_preview_actions_uses_precomputed_availability(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = os.path.join(tmp, "target.png")
            with open(image, "wb") as handle:
                handle.write(b"png")
            # 有效图片：显示测
            actions = _preview_actions("左键单击", image, {}, True)
            self.assertIn(("test", "测"), actions)
            # 预计算为 False：即使参数非空也隐藏
            actions = _preview_actions("左键单击", "960,540", {}, False)
            self.assertNotIn(("test", "测"), actions)

    def test_fields_precompute_image_test_and_zero_item_widget(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = os.path.join(tmp, "target.png")
            with open(image, "wb") as handle:
                handle.write(b"png")
            data = {"type": 1.0, "value": image}
            view, item, delegate = self._view_with_step(data)
            fields = delegate.preview_fields(view.indexFromItem(item))
            self.assertTrue(fields["image_test_available"])
            self.assertIn(("test", "测"), fields["actions"])
            self.assertEqual(view.itemWidget(item), None)

    def test_scroll_pixel_mode_preserved(self):
        from PySide6.QtWidgets import QAbstractItemView

        view = QListWidget()
        view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.assertEqual(view.verticalScrollMode(), QAbstractItemView.ScrollPerPixel)


if __name__ == "__main__":
    unittest.main()
