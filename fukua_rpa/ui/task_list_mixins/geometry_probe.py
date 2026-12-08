"""列表内一次性真实行测量（REVIEW-20261205-002）。

DESIGN: 预览度量必须与真实行同源。真实行的最终几何只有放进列表布局后才成立
（脱离列表的隐藏行只得到 QSS 单段高度，见 REVIEW-20261205-002 §2.3），因此本
模块复用应用自身的物化/去物化路径：``ensure_task_item_widget`` 取行、读几何、
``removeItemWidget`` + ``unregister_bound_row`` + ``deleteLater`` 回收。

测量只在倍率/主题/字体/样式表变化或首次出现步骤行时发生；paint 热路径只读缓存。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from ..task_row_geometry import RowGeometry, measure_row_geometry


class RowGeometryProbe:
    """按需测量一个真实步骤行（以及可选的输入时序行）的几何。"""

    def measure(self, view) -> RowGeometry | None:
        window = view.window()
        ensure = getattr(window, "ensure_task_item_widget", None)
        if not callable(ensure):
            return None
        step_item = self._pick_item(view)
        if step_item is None:
            return None
        scale = float(getattr(view, "_virtual_scale", 1.0) or 1.0)
        item_height = max(1, int(view.virtual_row_size_hint().height()))
        guard = getattr(view, "_virtual_refreshing", False)
        view._virtual_refreshing = True
        try:
            geometry = self._measure_item(
                view, ensure, step_item, scale, item_height
            )
            if geometry is None:
                return None
            if geometry.button_size("timeline") is None:
                timeline_item = self._pick_timeline_item(view)
                if timeline_item is not None and timeline_item is not step_item:
                    timeline = self._measure_item(
                        view, ensure, timeline_item, scale, item_height
                    )
                    if timeline is not None:
                        geometry = geometry.with_button(
                            "timeline", timeline.button_size("timeline")
                        )
            return geometry
        finally:
            view._virtual_refreshing = guard

    @staticmethod
    def _pick_timeline_item(view):
        for row in range(view.count()):
            item = view.item(row)
            data = item.data(Qt.UserRole)
            if not isinstance(data, dict):
                continue
            presentation = item.data(Qt.UserRole + 2)
            if isinstance(presentation, dict) and presentation.get("controls_hidden"):
                continue
            if data.get("type") == 29.0:
                return item
        return None

    @staticmethod
    def _pick_item(view):
        """选第一个有正文控件的步骤行；输入时序行同样可作为样本。"""
        for row in range(view.count()):
            item = view.item(row)
            data = item.data(Qt.UserRole)
            if not isinstance(data, dict):
                continue
            presentation = item.data(Qt.UserRole + 2)
            if isinstance(presentation, dict) and presentation.get("controls_hidden"):
                # 折叠分组的纯分组头没有正文控件，不能作为度量样本。
                continue
            return item
        return None

    def _measure_item(self, view, ensure, item, scale, item_height):
        existing = view.itemWidget(item)
        owned = existing is None
        before_hint = item.sizeHint()
        row = existing if existing is not None else ensure(item)
        if row is None:
            return None
        # 组合框/按钮的最终宽度由布局与字体度量决定。刷新期间视图关闭了
        # 更新，物化行可能停在中间宽度；显式按视口宽与 item 高重排一次，
        # 再跑两轮事件循环，避免读到中间宽度。
        layout = getattr(row, "layout", None)
        if callable(getattr(row, "resize", None)):
            row.resize(max(1, view.viewport().width()), max(1, item_height))
        if callable(getattr(layout, "invalidate", None)):
            layout.invalidate()
            layout.activate()
        QApplication.processEvents()
        QApplication.processEvents()
        try:
            geometry = measure_row_geometry(
                row, scale=scale, item_height=item_height
            )
        finally:
            if owned:
                self._release(view, item, row)
            else:
                item.setSizeHint(before_hint)
        return geometry

    @staticmethod
    def _release(view, item, row) -> None:
        view.removeItemWidget(item)
        unregister = getattr(view, "unregister_bound_row", None)
        if callable(unregister):
            unregister(item)
        try:
            row.hide()
            row.deleteLater()
        except RuntimeError:
            pass
        item.setSizeHint(view.virtual_row_size_hint())
        QApplication.processEvents()
