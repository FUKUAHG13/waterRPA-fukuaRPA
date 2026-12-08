"""从真实 ``TaskRow`` 读取的行几何（REVIEW-20261205-002）。

预览委托不再用经验公式推导控件尺寸：由列表内一次性物化的真实行测量，
预览与真实行共用同一份 :class:`RowGeometry`。本模块只读取已存在控件的
几何，不创建控件、不保存业务状态。

DESIGN: 字段框高、备注高、按钮尺寸等由 QSS + 布局 + 二次几何缩放共同决定，
其中文字按钮宽度与索引高度没有闭式解（见 REVIEW-20261205-002 §2.2），
因此以实测值为准；``to_metrics()`` 只把实测值注入既有 ``RowMetrics``，
不改变纯几何模块的职责。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace

from PySide6.QtGui import QFont

from .task_row_metrics import (
    INDEX_BASE_WIDTH,
    INDEX_PADDING,
    RowMetrics,
    scaled_metrics,
)

# 与预览委托的动作键一致：文字/设置按钮与删除/测试小按钮。
_TEXT_BUTTON_KEYS = ("file", "template", "pick", "config")
_SMALL_BUTTON_KEYS = ("test", "delete")
_TIMELINE_KEY = "timeline"


@dataclass(frozen=True)
class RowGeometry:
    """一次实测得到的行几何；``button_sizes`` 只包含实测时可用的键。"""

    scale: float
    field_box_height: int
    note_box_height: int
    note_min_width: int
    type_width: int
    index_label_height: int
    index_font: QFont
    row_container_height: int
    item_height: int
    margins: tuple[int, int, int, int]
    spacing: int
    button_sizes: tuple[tuple[str, int, int], ...]
    button_reserves: tuple[tuple[str, int], ...] = ()

    def button_map(self) -> dict[str, tuple[int, int]]:
        return {key: (width, height) for key, width, height in self.button_sizes}

    def reserve_map(self) -> dict[str, int]:
        return dict(self.button_reserves)

    def button_size(self, key: str) -> tuple[int, int] | None:
        for name, width, height in self.button_sizes:
            if name == key:
                return width, height
        return None

    def with_button(self, key: str, size: tuple[int, int] | None) -> RowGeometry:
        if size is None:
            return self
        sizes = {name: (width, height) for name, width, height in self.button_sizes}
        sizes[key] = (int(size[0]), int(size[1]))
        return replace(
            self,
            button_sizes=tuple(sorted((name, w, h) for name, (w, h) in sizes.items())),
        )

    def to_metrics(self) -> RowMetrics:
        """把实测值注入同一倍率的基础度量，供列布局/按钮/分栏共用。"""
        base = scaled_metrics(self.scale)
        left, top, right, bottom = self.margins
        return replace(
            base,
            field_box_height=max(1, int(self.field_box_height)),
            note_box_height=max(1, int(self.note_box_height)),
            note_min_width=max(0, int(self.note_min_width)),
            type_min_width=max(1, int(self.type_width)),
            index_label_height=max(1, int(self.index_label_height)),
            # 真实 StepIndexLabel 用未缩放的基准常量 + 已缩放字体计算宽度，
            # 因此这里显式回填基准常量，避免把倍率乘两次（1.5 下 54 vs 48）。
            index_base_width=INDEX_BASE_WIDTH,
            index_padding=INDEX_PADDING,
            row_container_height=max(1, int(self.row_container_height)),
            item_height=max(1, int(self.item_height)),
            controls_margin_left=max(0, int(left)),
            controls_margin_top=max(0, int(top)),
            controls_margin_right=max(0, int(right)),
            controls_margin_bottom=max(0, int(bottom)),
            controls_spacing=max(0, int(self.spacing)),
        )


def measure_row_geometry(row, *, scale: float, item_height: int) -> RowGeometry | None:
    """读取真实行的控件几何；缺少关键控件时返回 ``None``。"""
    type_combo = getattr(row, "type_combo", None)
    value_input = getattr(row, "value_input", None)
    note_display = getattr(row, "note_display", None)
    index_label = getattr(row, "index_label", None)
    layout = getattr(row, "layout", None)
    if None in (type_combo, value_input, note_display, index_label, layout):
        return None
    sizes: dict[str, tuple[int, int]] = {}
    reserves: dict[str, int] = {}
    for key, attribute in (
        ("file", "file_btn"),
        ("template", "template_capture_btn"),
        ("test", "recognition_test_btn"),
        ("pick", "pick_btn"),
        ("config", "cfg_btn"),
        ("delete", "del_btn"),
        (_TIMELINE_KEY, "timeline_edit_btn"),
    ):
        widget = getattr(row, attribute, None)
        if widget is None:
            continue
        try:
            if not widget.isVisible():
                continue
            sizes[key] = (int(widget.width()), int(widget.height()))
            reserves[key] = max(
                int(widget.minimumWidth()), int(widget.minimumSizeHint().width())
            )
        except RuntimeError:
            continue
    margins = layout.contentsMargins()
    return RowGeometry(
        scale=float(scale),
        field_box_height=int(type_combo.height()),
        note_box_height=int(note_display.minimumHeight()),
        note_min_width=int(note_display.minimumWidth()),
        type_width=max(int(type_combo.width()), int(type_combo.sizeHint().width())),
        index_label_height=int(index_label.height()),
        index_font=QFont(index_label.font()),
        row_container_height=int(row.height()),
        item_height=max(1, int(item_height)),
        margins=(int(margins.left()), int(margins.top()),
                 int(margins.right()), int(margins.bottom())),
        spacing=int(layout.spacing()),
        button_sizes=tuple(sorted((name, w, h) for name, (w, h) in sizes.items())),
        button_reserves=tuple(sorted(reserves.items())),
    )


def geometry_signature(scale: float, theme_mode: str, font: QFont,
                       stylesheet: str) -> tuple:
    """缓存键：倍率、主题、应用字体与样式表任一变化都重测。"""
    return (
        round(float(scale), 4),
        str(theme_mode or ""),
        str(font.family()),
        round(float(font.pointSizeF()), 2),
        hashlib.sha256(str(stylesheet or "").encode("utf-8")).hexdigest()[:16],
    )
