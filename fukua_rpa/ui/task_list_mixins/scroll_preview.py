# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportIndexIssue=false
"""主步骤列表滚动期的同版式轻量预览委托。

拖动右侧滚动条或普通滚动尚未来得及物化控件时，未物化的空行由本委托按
``TaskRow`` 的正常版式绘制（编号/动作/参数分列 + 分组标题），避免旧版纯文本
摘要占位与真实控件行同屏混杂。松手补齐后该行有了 itemWidget，委托自动让位，
保证预览到可编辑控件连续可见。

契约（见实施计划 3.2）：
1. 只对「未物化 + 有步骤数据 + text 为空 + 非手动拖拽」的行绘制；其余无条件 super().paint()。
2. 不覆写 sizeHint()（沿用 item 的 sizeHint 路径）。
3. paint() 纯只读：不写 item text/data/sizeHint，不调度刷新。
4. 颜色取自 palette / theme token，字体取自视图，度量取自 task_row_metrics。
"""

import contextlib
import copy
import os
import stat as stat_module
import time

from PySide6.QtCore import QEvent, QPersistentModelIndex, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QHelpEvent,
    QPainter,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLineEdit,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionViewItem,
)

from ...commands import command_code, command_name, command_names
from ...constants import TASK_TYPE_INPUT_TIMELINE
from ...profile_paths import resolve_profile_path
from ...workflow_metadata import normalize_step_note
from ...workflow_summary import task_drag_summary, unsupported_action_label
from .. import task_row_metrics as metrics
from ..lifecycle import is_runtime_editing_locked
from ..task_row_binding import normalize_lightweight_task_data
from ..task_row_icons import action_icon
from ..task_row_presentation import TASK_TYPE_TIPS
from ..theme import TASK_ROW_VISUAL_COLORS

# 缓存上限：防止长时间滚动时预览字段缓存无界增长
_FIELD_CACHE_LIMIT = 256

# B-02：图片文件状态在绘制之外刷新。周期检查覆盖外部删除/恢复；
# 滚动停止后的短防抖检查让用户停下后尽快看到「测」状态变化。
_IMAGE_STATE_REFRESH_MS = 1500
_IMAGE_STATE_SCROLL_DEBOUNCE_MS = 200
_IMAGE_STATE_LIMIT = 512

# REVIEW-20261204-005：v1.1.33 QSS 的视觉常量。只用于 QPainter 复刻外观，
# 不参与命中/列宽/行高计算，保持滚动与编辑几何同源。
_FIELD_BOX_HEIGHT = 30
_ROW_RADIUS = 6
_FIELD_RADIUS = 4
_BUTTON_RADIUS = 5
_GENERATED_SUMMARY_TYPES = frozenset({"直到条件成立", "多图动作映射"})


def _field_box_rect(rect, box_height=_FIELD_BOX_HEIGHT):
    """Return the v1.1.33-style control box inside a column cell.

    REVIEW-20261205-001：字段框高度按倍率/字段类型传入（150% 下 type/value
    为 69、note 为 46），不再固定 30px。
    """
    height = min(max(1, int(box_height)), max(1, rect.height()))
    return QRect(rect.left(), rect.top() + (rect.height() - height) // 2,
                 rect.width(), height)


def _visual_colors(palette):
    """v1.1.33 QSS light/dark tokens selected by the live palette."""
    dark = palette.color(QPalette.Base).lightness() < 128
    tokens = TASK_ROW_VISUAL_COLORS["dark" if dark else "light"]
    return {
        "dark": dark,
        "row_bg": QColor(tokens["row_bg"]),
        "row_border": QColor(tokens["row_border"]),
        "selected_bg": QColor(tokens["selected_bg"]),
        "selected_border": QColor(tokens["selected_border"]),
        "field_bg": QColor(tokens["field_bg"]),
        "field_border": QColor(tokens["field_border"]),
        "text": QColor(tokens["text"]),
        "muted": QColor(tokens["muted"]),
        "placeholder": QColor(tokens["placeholder"]),
        "group_border": QColor(tokens["group_border"]),
        "group_bg": [QColor(value) for value in tokens["group_bg"]],
        "group_title": QColor(tokens["group_title"]),
        "group_bar": [QColor(value) for value in tokens["group_bar"]],
        "button_ghost_text": QColor(tokens["button_ghost_text"]),
        "button_tonal_bg": QColor(tokens["button_tonal_bg"]),
        "button_tonal_border": QColor(tokens["button_tonal_border"]),
        "button_tonal_text": QColor(tokens["button_tonal_text"]),
    }


class _InlineTypeComboBox(QComboBox):
    """B-03：区分鼠标/popup 选型与关闭态键盘预选。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._inline_popup_shown = False

    def showPopup(self):
        # 只有真正展开过下拉，activated 才代表用户选型；关闭态 ↑/↓
        # 由委托 eventFilter 消费为“仅预选”，不会走到这里。
        self._inline_popup_shown = True
        super().showPopup()


class StepRowPreviewDelegate(QStyledItemDelegate):
    """未物化步骤行的同版式预览绘制委托（只读）。"""

    actionTriggered = Signal(int, str)
    groupToggleRequested = Signal(int, str)

    def __init__(self, view):
        super().__init__(view)
        self._view = view
        # key: (row, id(item), selected, notes) -> fields；带上限，随视图销毁。
        # INVARIANT：item.data() 每次返回新的 Python 包装对象，不能把 id(data)
        # 写进缓存键（旧实现因此从不命中，绘制期反复重建字段并重查图片路径）。
        # 数据变化由 model.dataChanged 精确失效对应行。
        self._field_cache = {}
        self._scaled_metrics_cache = None
        # FR-LAYOUT-20261204-002：齿轮/删除图标按 (key, size, style) 缓存，
        # paint 热路径只绘制已渲染的 QPixmap，不重复读取 SVG。
        self._icon_cache = {}
        # QStyle.standardIcon 每次构造 QIcon 也有成本；按 (key, style) 缓存
        # 图标来源，paint 只做字典查找。随 invalidate/样式变化清空。
        self._icon_sources = {}
        self._icon_size = None
        self._icon_size_style = None
        self._icon_dpr = None
        self._cache_key = None
        # v1.1.41：主题 token/画笔/字体/度量按调色板与字体缓存，供每次重绘复用。
        self._colors_key = None
        self._colors = None
        self._font_key = None
        self._base_font = QFont(view.font())
        self._bold_font = QFont(self._base_font)
        self._bold_font.setBold(True)
        self._base_metrics = QFontMetrics(self._base_font)
        self._pressed = None
        self._hover = None
        # B-02：图片存在性状态缓存与绘制外刷新定时器。paint 只读字段结果，
        # 不触发磁盘检查；周期/滚动停止/点击前三条路径负责更新。
        self._image_states = {}
        self._image_checked_ns = {}
        self._image_refresh_timer = QTimer(self)
        self._image_refresh_timer.setSingleShot(True)
        self._image_refresh_timer.timeout.connect(self._refresh_image_states)
        self._image_scroll_timer = QTimer(self)
        self._image_scroll_timer.setSingleShot(True)
        self._image_scroll_timer.setInterval(_IMAGE_STATE_SCROLL_DEBOUNCE_MS)
        self._image_scroll_timer.timeout.connect(self._refresh_image_states)
        # 冷缓存首次绘制只登记“待确认”，0 ms 定时器在绘制返回后查盘。
        self._image_pending_timer = QTimer(self)
        self._image_pending_timer.setSingleShot(True)
        self._image_pending_timer.timeout.connect(self._refresh_image_states)
        # 初始无图片步骤时三个定时器都不启动；首次图片字段登记后按需启动。
        scroll_bar_getter = getattr(view, "verticalScrollBar", None)
        if callable(scroll_bar_getter):
            scroll_bar_getter().valueChanged.connect(self._on_view_scrolled)
        model = view.model()
        if model is not None:
            # 只监听数据变化；modelReset 由列表的 _reset_scroll_preview_state
            # 统一调用 invalidate（委托可能先于模型销毁，避免析构期回调）。
            model.dataChanged.connect(self._on_model_data_changed)
        # FR-INLINE-20261204-003：字段级原位编辑器的临时派发状态。
        # _pending_field 只在 open_field_editor→createEditor 之间有效；
        # _active_field_editor 仅用于测试/诊断读取，不参与布局或业务判断。
        self._pending_field = None
        self._active_field_editor = None

    # ------------------------------------------------------------------
    # 判定与数据（供测试复用）
    # ------------------------------------------------------------------
    def _scale(self):
        """当前列表的界面倍率（与 update_virtual_row_height 同源）。"""
        try:
            return float(getattr(self._view, "_virtual_scale", 1.0) or 1.0)
        except (TypeError, ValueError):
            return 1.0

    def _row_metrics(self):
        """当前倍率下的行度量：优先使用列表内真实行实测几何。

        REVIEW-20261205-002：``s == 1.0`` 保持既有常量（100% 兼容分支），
        其余倍率用实测值；实测缺失时回退到纯公式，保证不崩溃。
        """
        scale = self._scale()
        cached = self._scaled_metrics_cache
        geometry = self._row_geometry()
        if cached is not None and cached[0] == scale and cached[1] is geometry:
            return cached[2]
        resolved = (
            geometry.to_metrics()
            if geometry is not None and scale != 1.0
            else metrics.scaled_metrics(scale)
        )
        self._scaled_metrics_cache = (scale, geometry, resolved)
        return resolved

    def _row_geometry(self):
        getter = getattr(self._view, "cached_row_geometry", None)
        if not callable(getter):
            return None
        try:
            return getter()
        except RuntimeError:
            return None

    def _size_overrides(self):
        """实测按钮尺寸（按动作键）；100% 只补 timeline 例外。"""
        geometry = self._row_geometry()
        if geometry is None:
            return {}
        sizes = geometry.button_map()
        if self._scale() == 1.0:
            timeline = sizes.get("timeline")
            return {"timeline": timeline} if timeline is not None else {}
        return sizes

    def _reserved_width(self, action_keys):
        """真实布局预留但绘制未占用的宽度（小按钮 45/49 等），由实测给出。"""
        geometry = self._row_geometry()
        if geometry is None:
            return 0
        reserves = geometry.reserve_map()
        sizes = geometry.button_map()
        total = 0
        for key in action_keys:
            reserve = reserves.get(key)
            drawn = sizes.get(key)
            if reserve is None or drawn is None:
                continue
            total += max(0, int(reserve) - int(drawn[0]))
        return total

    def _index_font_metrics(self):
        geometry = self._row_geometry()
        if geometry is not None:
            return QFontMetrics(geometry.index_font)
        return None

    def _notes_enabled(self):
        """Read the note-display switch from its real owner.

        FR-NOTE-20261204-001: the switch lives on ``window().workflow_editor``
        (WorkflowEditorController), not on the top-level window. Reading only
        ``window().show_step_notes`` always yielded False, so even if note
        drawing existed it never rendered. Keep the window attribute as a
        fallback for hosts that expose it directly.
        """
        owner = self._view.window()
        if owner is None:
            return False
        editor = getattr(owner, "workflow_editor", None)
        if editor is not None:
            return bool(getattr(editor, "show_step_notes", False))
        return bool(getattr(owner, "show_step_notes", False))

    # ------------------------------------------------------------------
    # B-02：图片文件状态（绘制外刷新）
    # ------------------------------------------------------------------
    @staticmethod
    def _read_image_state(path):
        try:
            info = os.stat(path)
        except (OSError, ValueError, TypeError):
            return (False, None, None)
        # 只有实际文件才允许显示「测」；目录、设备等即使存在也视为不可用。
        if not stat_module.S_ISREG(info.st_mode):
            return (False, None, None)
        return (True, int(info.st_mtime_ns), int(info.st_size))

    def _on_view_scrolled(self, _value):
        if self._image_states:
            self._image_scroll_timer.start()

    def _start_image_refresh_timer(self):
        if self._image_states and not self._image_refresh_timer.isActive():
            self._image_refresh_timer.start(_IMAGE_STATE_REFRESH_MS)

    def _schedule_image_refresh_now(self):
        if not self._image_pending_timer.isActive():
            self._image_pending_timer.start(0)

    def _image_available(self, path):
        """Return cached availability; never stat inside a paint call.

        A cold path is registered as pending (None) and resolved by the 0 ms
        timer after the current paint returns; ``preview_fields`` and the click
        guard may resolve it synchronously outside paint.
        """
        if not path:
            return False
        if path not in self._image_states:
            if len(self._image_states) >= _IMAGE_STATE_LIMIT:
                self._image_states.clear()
                self._image_checked_ns.clear()
            self._image_states[path] = None
            self._schedule_image_refresh_now()
            return False
        state = self._image_states.get(path)
        return bool(state and state[0])

    def _invalidate_image_paths(self, paths):
        targets = set(paths)
        if not targets:
            return
        for key, fields in list(self._field_cache.items()):
            if fields.get("image_path") in targets:
                self._field_cache.pop(key, None)

    def prune_stale_fields(self):
        """Drop field/image-state entries whose row item is gone or shifted.

        Structural deletion (``takeItem`` via the row-end delete button) does
        not emit ``dataChanged``; this removes the deleted row's image path so
        the periodic/scroll timers can stop querying it.
        """
        changed = False
        count = self._view.count()
        for key in list(self._field_cache):
            row, item_id = key[0], key[1]
            item = self._view.item(row) if 0 <= row < count else None
            if item is None or id(item) != item_id:
                self._field_cache.pop(key, None)
                changed = True
        live_paths = {
            fields.get("image_path")
            for fields in self._field_cache.values()
            if fields.get("image_path")
        }
        for path in list(self._image_states):
            if path not in live_paths:
                self._image_states.pop(path, None)
                self._image_checked_ns.pop(path, None)
                changed = True
        if not self._image_states:
            self._image_refresh_timer.stop()
            self._image_scroll_timer.stop()
            self._image_pending_timer.stop()
        return changed

    def refresh_image_states_now(self):
        """Re-check known image paths outside paint; repaint changed rows.

        Returns True when at least one path changed. Called by the periodic
        timer, the scroll-stop debounce, tests and the click-time guard.
        """
        self.prune_stale_fields()
        if not self._image_states:
            return False
        changed = []
        now_ns = time.monotonic_ns()
        for path, old_state in list(self._image_states.items()):
            new_state = self._read_image_state(path)
            self._image_checked_ns[path] = now_ns
            if new_state != old_state:
                self._image_states[path] = new_state
                changed.append(path)
        if changed:
            self._invalidate_image_paths(changed)
            self._view.viewport().update()
        self._start_image_refresh_timer()
        return bool(changed)

    def _refresh_image_states(self):
        self.refresh_image_states_now()

    def _refresh_fields_image_state(self, row, item, fields):
        """Refresh one row's image state outside paint and rebuild if changed."""
        path = fields.get("image_path")
        if not path:
            return fields
        old_state = self._image_states.get(path)
        new_state = self._read_image_state(path)
        self._image_states[path] = new_state
        self._image_checked_ns[path] = time.monotonic_ns()
        self._start_image_refresh_timer()
        if new_state == old_state:
            return fields
        self._invalidate_image_paths({path})
        data = item.data(Qt.UserRole)
        if not isinstance(data, dict):
            return fields
        self._view.viewport().update()
        return self._fields_for(row, item, data)

    def refresh_image_state_for_row(self, row):
        """Click-time guard: re-check one row's image file before dispatching."""
        if not (0 <= row < self._view.count()):
            return False
        item = self._view.item(row)
        if item is None:
            return False
        data = item.data(Qt.UserRole)
        if not isinstance(data, dict):
            return False
        fields = self._cached_fields(row, item)
        if fields is None:
            fields = self._fields_for(row, item, data)
        else:
            fields = self._refresh_fields_image_state(row, item, fields)
        return bool(fields.get("image_test_available", False))

    def _preview_item(self, index):
        """Cheap previewability check that does not convert the item payload."""
        if not index.isValid():
            return None
        view = self._view
        item = view.item(index.row())
        if item is None or item.isHidden():
            return None
        # 手动拖拽期仍由委托绘制同一套紧凑行；移动语义只由 badge/插入线表达，
        # 不再把 item.text() 写成摘要后让位给裸文本绘制。
        # 已有控件的行由 widget 绘制
        if view.itemWidget(item) is not None:
            return None
        # 有文本（手动拖拽摘要/其它）时让位
        if item.text():
            return None
        return item

    def _preview_item_data(self, index):
        """Return ``(item, data)`` once for paths that need the payload.

        item.data() converts the stored QVariant to a fresh Python object on
        every call. The paint hot path only converts on a field-cache miss;
        repeat paints reuse cached fields without touching the payload.
        """
        item = self._preview_item(index)
        if item is None:
            return None, None
        # 必须有结构化步骤数据（FR-SCROLL-20261203-002：所有未物化行都由
        # 委托绘制，短列表与拖拽期同样适用）。
        data = item.data(Qt.UserRole)
        if not isinstance(data, dict):
            return None, None
        return item, data

    def should_preview(self, index):
        """是否应对该 index 绘制预览（纯只读判定）。"""
        item, _data = self._preview_item_data(index)
        return item is not None

    def preview_fields(self, index):
        """返回绘制所需字段，按行身份缓存；数据变化时精确失效。"""
        view = self._view
        row = index.row()
        item = view.item(row)
        if item is None:
            return {}
        data = item.data(Qt.UserRole)
        if not isinstance(data, dict):
            return {}
        fields = self._fields_for(row, item, data)
        # 只读诊断/命中路径可以安全地做一次轻量刷新；paint 不调用本方法，
        # 因此不会把磁盘检查带进滚动重绘。
        if fields.get("image_path"):
            fields = self._refresh_fields_image_state(row, item, fields)
        return fields

    def _fields_key(self, row, item):
        # INVARIANT：缓存 key 必须含选中态与备注开关。ExtendedSelection 下选中
        # 未物化预览行时 data 对象不变；切换「显示步骤备注」时 data 同样不变，
        # 若 key 只含行身份，selected/show_note 字段陈旧，背景与备注不刷新。
        # B-01：步号列宽由 maximum_index（= 当前行数）决定；新增/粘贴/删除
        # 可能不改变旧行数据且等值 setData 不发 dataChanged，因此行数必须进入
        # key，确保 9↔10、99↔100 后所有行的列宽、绘制与命中共用同一口径。
        return (
            row,
            id(item),
            bool(item.isSelected()),
            self._notes_enabled(),
            self._view.count(),
        )

    def _cached_fields(self, row, item):
        """Return cached fields without converting the item payload."""
        return self._field_cache.get(self._fields_key(row, item))

    def _fields_for(self, row, item, data):
        key = self._fields_key(row, item)
        cached = self._field_cache.get(key)
        if cached is not None:
            return cached
        fields = self._build_fields(row, item, data)
        if len(self._field_cache) >= _FIELD_CACHE_LIMIT:
            self._field_cache.clear()
        self._field_cache[key] = fields
        return fields

    def _on_model_data_changed(self, top_left, bottom_right, _roles=None):
        """Drop cached fields for rows whose step data changed.

        Called on the UI thread by the model signal; the row list is bounded by
        the changed range (usually one row). This is what lets the cache key use
        the stable item wrapper instead of the per-call data wrapper.
        """
        if not top_left.isValid():
            self.invalidate()
            return
        start = top_left.row()
        end = bottom_right.row()
        if end - start >= _FIELD_CACHE_LIMIT:
            self.invalidate()
            return
        for key in [key for key in self._field_cache if start <= key[0] <= end]:
            self._field_cache.pop(key, None)

    def _build_fields(self, row, item, data):
        presentation = item.data(Qt.UserRole + 2)
        presentation = presentation if isinstance(presentation, dict) else {}
        headers = presentation.get("headers", [])
        headers = [h for h in headers if isinstance(h, dict)][:3]  # 最多 3 层，与真实行 3 frame 一致
        depth = max(0, min(3, int(presentation.get("depth", 0))))

        owner = self._view.window()
        settings_mode = "simple"
        if owner is not None:
            getter = getattr(owner, "current_settings_mode", None)
            if callable(getter):
                settings_mode = str(getter())
        show_note = self._notes_enabled()

        summary = str(item.data(Qt.UserRole + 1) or "").strip()
        if not summary:
            summary = task_drag_summary(data, row + 1, settings_mode)

        # REVIEW-20261204-005：动作与参数从结构化字段独立取列，不再把
        # "动作 | 参数" 摘要整段当成动作框内容；只有生成摘要类动作沿用摘要参数。
        try:
            raw_type = float(data.get("type", 1.0))
            raw_type_valid = True
        except (TypeError, ValueError):
            raw_type = data.get("type", "")
            raw_type_valid = False
        command_label = (
            command_name(raw_type) if raw_type_valid
            else unsupported_action_label(raw_type)
        )
        if command_label == "未知操作":
            command_label = unsupported_action_label(raw_type)
        value = str(data.get("value", "") or "").replace("\n", " ").strip()
        if command_label in _GENERATED_SUMMARY_TYPES:
            value = _split_summary(summary)[1]
        value_placeholder = ""
        if not value:
            if command_label in TASK_TYPE_TIPS:
                value_placeholder = TASK_TYPE_TIPS[command_label][1]
            elif command_label.startswith("当前版本不支持"):
                value_placeholder = "当前版本不支持此动作，原始参数已保留"
        # REVIEW-20261204-006 / B-02：沿用 v1.1.33 的 image_test_available 判定——
        # 只有图片类动作 + 非直接坐标 + 图片文件真实存在时才显示「测」。
        # 存在性走委托的绘制外状态缓存；paint 只读 fields["actions"]。
        # 空参数/坐标/缺失路径均返回 False。
        image_path = _preview_image_path(command_label, value, owner)
        image_test_available = bool(
            image_path
            and _preview_image_test_available(
                command_label,
                value,
                owner,
                state_provider=self._image_available,
            )
        )
        type_label = command_label
        # FR-LAYOUT-20261204-002：真实只显示 修/停/断 三个内联标记；「组」
        # 由分组标题帧表达，「注」「隐」由备注列/样式表达。委托过滤掉这些
        # 摘要标记，避免列宽比真实行多一列。
        marks = [
            mark for mark in _summary_marks(summary)
            if mark in ("修", "停", "断")
        ]
        return {
            "row": row,
            "index": f"{row + 1}.",
            "type": type_label,
            "value": value,
            "value_placeholder": value_placeholder,
            "marks": marks,
            "headers": headers,
            "depth": depth,
            "controls_hidden": bool(presentation.get("controls_hidden", False)),
            "group_start": bool(presentation.get("group_start", False)),
            "group_end": bool(presentation.get("group_end", False)),
            "selected": bool(item.isSelected()),
            "settings_mode": settings_mode,
            "show_note": show_note,
            # FR-NOTE-20261204-001：与真实行的 normalize_editor_metadata 同源；
            # 关闭显示时仅不绘制，备注仍保留在 item data 中（data_id 不变）。
            "note": normalize_step_note(data.get("step_note", "")),
            "maximum_index": max(1, self._view.count()),
            "command_name": command_label,
            "raw_type": raw_type,
            "image_path": image_path,
            "image_test_available": image_test_available,
            "actions": _preview_actions(command_label, value, data, image_test_available),
            # 每份字段自带按 (宽, 高, 字体) 缓存的相对布局与已截断文本；字段
            # 因数据变化重建时随旧字段一起丢弃，不需要单独失效。
            "_layout": {},
        }

    def invalidate(self):
        """清空缓存（切换方案/缩放/关窗时由宿主调用）；无副作用。"""
        self._field_cache.clear()
        self._scaled_metrics_cache = None
        self._icon_cache.clear()
        self._icon_sources.clear()
        self._icon_size = None
        self._icon_size_style = None
        self._icon_dpr = None
        self._cache_key = None
        self._image_states.clear()
        self._image_checked_ns.clear()
        self._image_refresh_timer.stop()
        self._image_scroll_timer.stop()
        self._image_pending_timer.stop()

    # ------------------------------------------------------------------
    # v1.1.41：重绘常量复用（字体/度量/主题画笔）
    # ------------------------------------------------------------------
    def _ensure_font_cache(self):
        """Return cached base/bold fonts and base metrics for the view font."""
        font = self._view.font()
        key = font.key()
        if key != self._font_key:
            self._font_key = key
            self._base_font = QFont(font)
            self._bold_font = QFont(font)
            self._bold_font.setBold(True)
            self._base_metrics = QFontMetrics(self._base_font)
        return self._base_font, self._bold_font, self._base_metrics

    def _theme_colors(self, palette):
        """Cached v1.1.33 tokens plus ready-made brushes/pens for the hot path."""
        key = palette.cacheKey()
        colors = self._colors
        if key != self._colors_key or colors is None:
            colors = _visual_colors(palette)
            colors["row_brush"] = QBrush(colors["row_bg"])
            colors["selected_row_brush"] = QBrush(colors["selected_bg"])
            colors["field_brush"] = QBrush(colors["field_bg"])
            colors["tonal_brush"] = QBrush(colors["button_tonal_bg"])
            colors["row_border_pen"] = QPen(colors["row_border"], 1)
            colors["selected_border_pen"] = QPen(colors["selected_border"], 2)
            colors["field_border_pen"] = QPen(colors["field_border"], 1)
            colors["group_border_pen"] = QPen(colors["group_border"], 1)
            colors["tonal_border_pen"] = QPen(colors["button_tonal_border"], 1)
            colors["group_bg_brushes"] = [
                QBrush(value) for value in colors["group_bg"]
            ]
            colors["group_bar_brushes"] = [
                QBrush(value) for value in colors["group_bar"]
            ]
            muted = QColor(colors["group_title"])
            muted.setAlpha(190)
            colors["group_title_muted"] = muted
            self._colors_key = key
            self._colors = colors
        return colors

    # ------------------------------------------------------------------
    # FR-INLINE-20261204-003：字段级原位编辑
    #
    # 目标行的整行仍由本委托按统一版式绘制，只在命中的字段矩形上创建
    # QLineEdit / QComboBox。绝不调用 ensure_task_item_widget()，行高、列边界
    # 与行尾齿轮/删除按钮因此与进入编辑前完全一致。
    # ------------------------------------------------------------------
    def open_field_editor(self, index, field):
        """Open one field editor in place; return True when it was created.

        不使用 ``QAbstractItemView.edit()``：Qt 会把编辑器登记为 itemWidget，
        虚拟化回收与「零整行控件」契约都会被误判。这里只把字段编辑器作为
        viewport 子控件放在委托的同一字段矩形上，itemWidget 始终保持 None。
        """

        if field not in ("type", "value", "note") or not index.isValid():
            return False
        if is_runtime_editing_locked(self._view.window()):
            return False
        if not self.should_preview(index):
            return False
        item = self._view.item(index.row())
        if item is None:
            return False
        previous = self._active_field_editor
        if previous is not None:
            self._close_inline_editor(previous, commit=True)
        option = QStyleOptionViewItem()
        option.rect = self._view.visualRect(index)
        option.palette = self._view.palette()
        self._pending_field = (QPersistentModelIndex(index), field)
        try:
            editor = self.createEditor(self._view.viewport(), option, index)
        finally:
            self._pending_field = None
        if editor is None:
            return False
        self.setEditorData(editor, index)
        self.updateEditorGeometry(editor, option, index)
        editor.installEventFilter(self)
        editor.show()
        editor.setFocus()
        if isinstance(editor, QLineEdit):
            editor.selectAll()
        return True

    @staticmethod
    def _inline_combo_popup_active(editor):
        """动作编辑器自身的下拉列表展开或持有焦点时，编辑器仍需保持可用。

        REVIEW-20261204-004：点击 QComboBox 箭头会把焦点交给
        QComboBoxListView（popup）。这不是用户离开字段，不能走提交关闭链。
        """
        if not isinstance(editor, QComboBox):
            return False
        try:
            popup = editor.view()
        except RuntimeError:
            return False
        if popup is None:
            return False
        # 箭头按下后 popup 可能先于 focusWidget() 更新为 QComboBoxListView，
        # 因此 popup 可见即视为仍在同一次编辑内。
        if popup.isVisible():
            return True
        focus = QApplication.focusWidget()
        if focus is None:
            return False
        if focus is popup or popup.isAncestorOf(focus):
            return True
        viewport_getter = getattr(popup, "viewport", None)
        if callable(viewport_getter):
            try:
                viewport = viewport_getter()
            except RuntimeError:
                return False
            if viewport is not None and (
                focus is viewport or viewport.isAncestorOf(focus)
            ):
                return True
        return False

    @staticmethod
    def _move_inline_combo_index(editor, delta):
        """B-03：关闭态 ↑/↓ 只移动候选项，不提交、不关闭。"""
        count = editor.count()
        if count <= 0:
            return False
        index = editor.currentIndex()
        model = editor.model()
        candidate = index + delta
        while 0 <= candidate < count:
            item = model.item(candidate) if model is not None else None
            if item is None or item.isEnabled():
                editor.setCurrentIndex(candidate)
                return True
            candidate += delta
        return False

    def _on_inline_type_activated(self, editor, *_args):
        """Commit only when the activation came from an open popup."""
        if getattr(editor, "_inline_popup_shown", False):
            self._close_inline_editor(editor, commit=True)

    def eventFilter(self, obj, event):
        if obj is self._active_field_editor:
            if event.type() == QEvent.KeyPress:
                # B-03：QComboBox 关闭态按 ↓/↑ 会发 activated；旧实现把它
                # 当鼠标选型直接提交。这里先消费为纯预选，Enter 才确认。
                if isinstance(obj, QComboBox) and not self._inline_combo_popup_active(obj):
                    if event.key() == Qt.Key_Down:
                        self._move_inline_combo_index(obj, 1)
                        return True
                    if event.key() == Qt.Key_Up:
                        self._move_inline_combo_index(obj, -1)
                        return True
                if event.key() in (Qt.Key_Return, Qt.Key_Enter):
                    QTimer.singleShot(
                        0, lambda editor=obj: self._close_inline_editor(
                            editor, commit=True
                        )
                    )
                    return True
                if event.key() == Qt.Key_Escape:
                    QTimer.singleShot(
                        0, lambda editor=obj: self._close_inline_editor(
                            editor, commit=False
                        )
                    )
                    return True
            if event.type() == QEvent.FocusOut:
                # REVIEW-20261204-004：焦点进入动作字段自身的下拉列表属于
                # 同一次编辑，不能提交/销毁编辑器；真正的鼠标选型由 activated
                # 一次提交，键盘 Return/Escape 仍走上面的显式分支。
                if not self._inline_combo_popup_active(obj):
                    QTimer.singleShot(
                        0, lambda editor=obj: self._close_inline_editor(
                            editor, commit=True
                        )
                    )
                return False
        return super().eventFilter(obj, event)

    def _close_inline_editor(self, editor, *, commit):
        if self._active_field_editor is not editor:
            return
        self._active_field_editor = None
        if commit:
            index = getattr(editor, "_inline_index", None)
            if index is not None and index.isValid():
                with contextlib.suppress(RuntimeError):
                    self.setModelData(editor, None, index)
        with contextlib.suppress(RuntimeError):
            editor.removeEventFilter(self)
            editor.hide()
            editor.deleteLater()
        self._view.viewport().update()

    def sync_inline_editor_geometry(self):
        """Keep the field editor aligned with its row during pixel scrolling."""

        editor = self._active_field_editor
        if editor is None:
            return
        index = getattr(editor, "_inline_index", None)
        if index is None or not index.isValid():
            self._close_inline_editor(editor, commit=False)
            return
        item = self._view.item(index.row())
        if item is None or item.isHidden():
            self._close_inline_editor(editor, commit=True)
            return
        option = QStyleOptionViewItem()
        option.rect = self._view.visualRect(index)
        option.palette = self._view.palette()
        self.updateEditorGeometry(editor, option, index)

    def discard_inline_editor(self):
        """Drop a live editor without writing back (model reset / view teardown)."""

        editor = self._active_field_editor
        if editor is not None:
            self._close_inline_editor(editor, commit=False)

    def active_field_editor(self):
        """Return the live inline editor (diagnostics/tests only)."""

        editor = self._active_field_editor
        try:
            return editor if editor is not None and editor.isVisible() else None
        except RuntimeError:
            self._active_field_editor = None
            return None

    def _inline_settings_mode(self):
        owner = self._view.window()
        getter = getattr(owner, "current_settings_mode", None)
        return str(getter()) if callable(getter) else "simple"

    @staticmethod
    def _inline_type_name(data):
        try:
            raw_type = float(data.get("type", 1.0))
        except (TypeError, ValueError):
            raw_type = data.get("type", "")
        return command_name(raw_type)

    def createEditor(self, parent, option, index):
        pending = self._pending_field
        self._pending_field = None
        if pending is None:
            return super().createEditor(parent, option, index)
        pending_index, field = pending
        if not pending_index.isValid() or pending_index.row() != index.row():
            return super().createEditor(parent, option, index)
        item = self._view.item(index.row())
        data = item.data(Qt.UserRole) if item is not None else None
        if not isinstance(data, dict):
            return super().createEditor(parent, option, index)

        editor = (
            _InlineTypeComboBox(parent) if field == "type" else QLineEdit(parent)
        )
        editor.setObjectName(f"inline{field.capitalize()}Editor")
        editor._inline_field = field
        editor._inline_index = QPersistentModelIndex(index)
        editor._inline_row = index.row()
        editor._inline_before = copy.deepcopy(data)
        owner = self._view.window()
        snapshot = getattr(owner, "snapshot_tasks", None)
        editor._inline_snapshot = snapshot() if callable(snapshot) else None
        self._active_field_editor = editor
        # DEFECT-20261204-003：此前 type 编辑器延迟 showPopup()，
        # popup 的焦点变化触发 eventFilter 的 FocusOut → close(commit=True)，
        # 真实桌面首击后编辑器在几个事件循环内即被销毁。这里不再自动弹窗：
        # 首击只打开保持焦点的 QComboBox，用户再次点击箭头即可选型。
        # REVIEW-20261204-004：鼠标在下拉列表中选中动作后由 activated 提交一次；
        # _close_inline_editor 会先清空 _active_field_editor，后续 FocusOut/Return
        # 的同名调用自然成为 no-op，避免重复写回。
        if field == "type":
            # B-03：只有展开过 popup 的 activated 才是用户选型；关闭态
            # ↑/↓ 已在 eventFilter 消费为预选，不再提前提交。
            editor.activated.connect(
                lambda *_args, current=editor: self._on_inline_type_activated(
                    current
                )
            )
        return editor

    def setEditorData(self, editor, index):
        field = getattr(editor, "_inline_field", None)
        if field not in ("type", "value", "note"):
            super().setEditorData(editor, index)
            return
        item = self._view.item(index.row())
        data = item.data(Qt.UserRole) if item is not None else {}
        data = data if isinstance(data, dict) else {}
        if field == "type":
            name = self._inline_type_name(data)
            # DEFECT-20261204-003：此前只塞入一个被禁用的当前项，编辑器虽打开
            # 却无法选型。按真实 TaskRow 的口径填充可选项，保留当前高级动作。
            editor.addItems(
                command_names(
                    include_advanced=self._inline_settings_mode() == "advanced",
                    preserve_names=(name,),
                )
            )
            if editor.findText(name) < 0:
                editor.insertItem(0, name)
            editor.setCurrentText(name)
        elif field == "note":
            editor.setText(normalize_step_note(data.get("step_note", "")))
            editor.setPlaceholderText("备注")
        else:
            editor.setText(str(data.get("value", "") or ""))

    def updateEditorGeometry(self, editor, option, index):
        field = getattr(editor, "_inline_field", None)
        if field in ("type", "value", "note"):
            opt = QStyleOptionViewItem(option)
            opt.rect = self._view.visualRect(index)
            opt.palette = self._view.palette()
            item = self._view.item(index.row())
            data = item.data(Qt.UserRole) if item is not None else None
            if isinstance(data, dict):
                rect = self.preview_rects(opt, self.preview_fields(index))[
                    "columns"
                ].get(field)
                if rect is not None and rect.width() > 0:
                    # REVIEW-20261204-005：编辑器落在绘制出的 v1.1.33 控件框上，
                    row_metrics = self._row_metrics()
                    box_height = (
                        row_metrics.note_box_height
                        if field == "note"
                        else row_metrics.field_box_height
                    )
                    editor.setGeometry(_field_box_rect(rect, box_height))
                    return
        super().updateEditorGeometry(editor, option, index)

    def setModelData(self, editor, model, index):
        field = getattr(editor, "_inline_field", None)
        if field not in ("type", "value", "note"):
            super().setModelData(editor, model, index)
            return
        owner = self._view.window()
        if is_runtime_editing_locked(owner):
            return
        persistent = getattr(editor, "_inline_index", None)
        if persistent is not None and persistent.isValid():
            row = persistent.row()
        else:
            row = getattr(editor, "_inline_row", -1)
        if not (0 <= row < self._view.count()):
            return
        item = self._view.item(row)
        current = item.data(Qt.UserRole) if item is not None else None
        if not isinstance(current, dict):
            return
        before = getattr(editor, "_inline_before", current)
        updated = copy.deepcopy(before)
        if field == "type":
            code = command_code(editor.currentText())
            if code is None:
                return  # 禁用占位项（未注册类型）不得被误写回
            updated["type"] = code
        elif field == "note":
            updated["step_note"] = normalize_step_note(editor.text())
        else:
            updated["value"] = editor.text()
        updated = normalize_lightweight_task_data(updated)
        if updated == current:
            return
        summary = task_drag_summary(updated, row + 1, self._inline_settings_mode())
        item.setData(Qt.UserRole, updated)
        item.setData(Qt.UserRole + 1, summary)
        item.setText("")
        self.invalidate()
        self._view.viewport().update()
        snapshot = getattr(editor, "_inline_snapshot", None)
        if snapshot is not None and callable(getattr(owner, "push_undo_snapshot", None)):
            owner.push_undo_snapshot(snapshot)
        if callable(getattr(owner, "mark_profile_dirty", None)):
            owner.mark_profile_dirty()
        if isinstance(snapshot, list) and callable(getattr(owner, "log_task_edit", None)):
            before_row = snapshot[row] if 0 <= row < len(snapshot) else before
            source = {"type": "指令类型", "value": "步骤内容", "note": "备注"}[field]
            owner.log_task_edit(row + 1, before_row, updated, source)

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paint(self, painter, option, index):
        # v1.1.41：纯滚动命中字段缓存时完全不转换 item payload；只有首次
        # 绘制该行或步骤数据变化（dataChanged 已失效缓存）才读取 dict。
        item = self._preview_item(index)
        if item is None:
            super().paint(painter, option, index)
            return
        row = index.row()
        fields = self._cached_fields(row, item)
        if fields is None:
            data = item.data(Qt.UserRole)
            if not isinstance(data, dict):
                super().paint(painter, option, index)
                return
            fields = self._fields_for(row, item, data)
        self.draw_preview(painter, option, fields)

    def _local_layout(self, option, fields):
        """Return the row-local (0,0) layout, cached per size/font."""
        rect = option.rect
        _base_font, _bold_font, fm = self._ensure_font_cache()
        layout_cache = fields.get("_layout")
        row_metrics = self._row_metrics()
        # 列表发布新的实测几何时清空字段和布局缓存。
        key = (rect.width(), rect.height(), self._font_key, row_metrics)
        layout = layout_cache.get(key) if layout_cache is not None else None
        if layout is None:
            layout = self._build_layout(
                QRect(0, 0, rect.width(), rect.height()), fields, fm, row_metrics
            )
            if layout_cache is not None:
                if len(layout_cache) >= 8:
                    layout_cache.clear()
                layout_cache[key] = layout
        return layout

    def preview_rects(self, option, fields):
        """供测试断言的列矩形（与 paint 同源，不重复布局逻辑）。"""
        layout = self._local_layout(option, fields)
        return _translate_preview_rects(
            layout, option.rect.left(), option.rect.top()
        )

    def _build_layout(self, rect, fields, fm, row_metrics):
        """Compute row-local geometry and elided text once per size/font."""
        scale = self._scale()
        content_rect = rect.adjusted(2, 0, -2, 0) if scale > 1.0 else rect
        header_h = self._header_height()
        headers = fields["headers"]
        header_rects = []
        top = rect.top()
        for header in headers:
            hrect = QRect(content_rect.left(), top, content_rect.width(), header_h)
            title = str(header.get("name", "未命名分组"))
            count_text = f"{max(1, int(header.get('count', 1)))} 步"
            layout = metrics.header_layout(
                hrect,
                int(header.get("depth", 1)),
                title_width=max(1, fm.horizontalAdvance(title)),
                count_width=max(1, fm.horizontalAdvance(count_text)),
                row_metrics=row_metrics,
            )
            header_rects.append(
                {
                    "rect": hrect,
                    "layout": layout,
                    "header": header,
                    "texts": {
                        "title": metrics.elide(fm, title, layout["title"].width()),
                        "count": metrics.elide(
                            fm, count_text, layout["count"].width()
                        ),
                        "arrow": (
                            "▸"
                            if bool(header.get("collapsed", False))
                            else "▾"
                        ),
                    },
                }
            )
            top += header_h

        body_top = top
        body_h = rect.bottom() - body_top
        # QRect.bottom() 是闭区间末行；100% 沿用既有 1px 语义保持现状，
        # 高倍率下补足该行，使 85px item 的正文区正好容纳 69px 字段框。
        if scale != 1.0:
            body_h += 1
        body = QRect(
            content_rect.left(), body_top, content_rect.width(),
            max(0, body_h),
        )
        actions = fields.get("actions", [])
        # 编号列宽与真实 StepIndexLabel 同源：高倍率下用实测标签字体取文字宽度，
        # 100% 沿用视图字体（既有闭区间语义）。
        measured_index_fm = self._index_font_metrics()
        index_fm = (
            measured_index_fm
            if measured_index_fm is not None and scale != 1.0
            else fm
        )
        # 按钮尺寸以真实行实测值为准（100% 只补 timeline 例外）。
        width_overrides = self._size_overrides()
        cols = metrics.content_columns(
            body,
            depth=fields["depth"],
            maximum_index=fields["maximum_index"],
            metrics=index_fm,
            mark_count=len(fields["marks"]),
            right_buttons=len(actions),
            row_metrics=row_metrics,
            action_keys=[key for key, _label in actions],
            width_overrides=width_overrides,
        )
        action_rects = metrics.action_button_rects(
            cols["actions"], actions, row_metrics,
            width_overrides=width_overrides,
        )
        # FR-NOTE-20261204-001：用与真实行同源的 42%/72px 规则切分参数列，
        # 关闭备注时 note 为 0 宽，既有列几何与契约保持不变。
        value_rect, note_rect = metrics.note_value_split(
            body,
            cols["value"],
            show_note=fields.get("show_note", False),
            row_metrics=row_metrics,
            reserved_width=self._reserved_width(
                [key for key, _label in actions]
            ),
        )
        cols["value"] = value_rect
        cols["note"] = note_rect
        # 编号列：宽与真实 StepIndexLabel 同源；高倍率下真实标签随行高拉伸
        # （150% 为 65），预览取字段框高 - 4 并在单元格内垂直居中。
        index_cell = cols["index"]
        index_label_h = min(
            int(row_metrics.index_label_height), max(1, index_cell.height())
        )
        index_label = QRect(
            index_cell.left(),
            index_cell.top() + (index_cell.height() - index_label_h) // 2,
            index_cell.width(),
            index_label_h,
        )

        type_box = _field_box_rect(cols["type"], row_metrics.field_box_height)
        type_text = type_box.adjusted(8, 0, -8, 0)
        value_box = _field_box_rect(cols["value"], row_metrics.field_box_height)
        value_text = value_box.adjusted(8, 0, -8, 0)
        plain_value = fields["value"]
        placeholder = fields.get("value_placeholder", "")
        texts = {
            "index": metrics.elide(fm, fields["index"], cols["index"].width()),
            "type": metrics.elide(fm, fields["type"], type_text.width()),
            "value": metrics.elide(fm, plain_value, value_text.width()),
            "value_placeholder": metrics.elide(
                fm, placeholder, value_text.width()
            ),
            "note": "",
        }
        note_rect = cols.get("note")
        if fields.get("show_note") and note_rect is not None and note_rect.width() > 0:
            note_box = _field_box_rect(note_rect, row_metrics.note_box_height)
            note_text = note_box.adjusted(8, 0, -8, 0)
            texts["note"] = metrics.elide(
                fm, fields.get("note", "") or "备注", note_text.width()
            )
        action_texts = {}
        for key, action_rect in action_rects:
            # 齿轮/删除是图标按钮，不绘制文字，跳过文本测量。
            if key in ("config", "delete"):
                continue
            label = _action_label(actions, key)
            if key == "file":
                action_texts[key] = metrics.elide(
                    fm, label, max(0, action_rect.width() - 4)
                )
            else:
                box = action_rect.adjusted(0, 1, 0, -1)
                action_texts[key] = metrics.elide(
                    fm, label, max(0, box.width() - 4)
                )
        return {
            "headers": header_rects,
            "body": body,
            "columns": cols,
            "actions": action_rects,
            "index_label": index_label,
            "texts": texts,
            "action_texts": action_texts,
        }

    def _header_height(self):
        height = getattr(
            self._view,
            "_virtual_group_header_height",
            metrics.GROUP_HEADER_HEIGHT,
        )
        return max(1, int(height))

    def draw_preview(self, painter, option, fields):
        # v1.1.41：绘制在行本地坐标完成，整行只做一次 painter.translate；
        # 不再为每行每列复制/平移十余个 QRect（逐像素滚动时省下可观的分配）。
        layout = self._local_layout(option, fields)
        local_option = QStyleOptionViewItem(option)
        local_option.rect = QRect(
            0, 0, option.rect.width(), option.rect.height()
        )
        painter.save()
        try:
            painter.setRenderHint(QPainter.TextAntialiasing, True)
            painter.translate(option.rect.left(), option.rect.top())
            self._draw_background(painter, local_option, fields)
            for hinfo in layout["headers"]:
                self._draw_header(painter, hinfo, local_option)
            if not fields["controls_hidden"]:
                self._draw_body(painter, local_option, fields, layout)
        finally:
            painter.restore()

    def _draw_background(self, painter, option, fields):
        """Recreate the v1.1.33 ``QFrame#taskRow`` frame with QPainter."""
        rect = option.rect.adjusted(2, 1, -2, -2)
        if rect.width() <= 2 or rect.height() <= 2:
            rect = option.rect
        colors = self._theme_colors(option.palette)
        selected = bool(fields["selected"])

        painter.setPen(Qt.NoPen)
        painter.setBrush(
            colors["selected_row_brush"] if selected else colors["row_brush"]
        )
        painter.drawRoundedRect(rect, _ROW_RADIUS, _ROW_RADIUS)

        depth = max(0, min(3, int(fields["depth"])))
        if depth:
            bar_width = (3, 5, 7)[depth - 1]
            bar = QRect(rect.left() + 1, rect.top() + 2,
                        bar_width, max(1, rect.height() - 4))
            painter.setBrush(colors["group_bar_brushes"][depth - 1])
            painter.drawRect(bar)

        painter.setBrush(Qt.NoBrush)
        painter.setPen(
            colors["selected_border_pen"] if selected
            else colors["row_border_pen"]
        )
        painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1),
                                _ROW_RADIUS, _ROW_RADIUS)

    def _draw_header(self, painter, hinfo, option):
        """Recreate the v1.1.33 ``QFrame#taskGroupHeader`` title bar."""
        header = hinfo["header"]
        layout = hinfo["layout"]
        rect = hinfo["rect"]
        colors = self._theme_colors(option.palette)
        depth = max(1, min(3, int(header.get("depth", 1))))
        _base_font, bold_font, _fm = self._ensure_font_cache()

        painter.fillRect(rect.adjusted(2, 0, -2, 0),
                         colors["group_bg_brushes"][depth - 1])
        painter.setPen(colors["group_border_pen"])
        painter.drawLine(rect.left() + 2, rect.bottom() - 1,
                         rect.right() - 2, rect.bottom() - 1)

        texts = hinfo.get("texts", {})
        painter.setPen(colors["group_title"])
        painter.drawText(layout["toggle"], Qt.AlignCenter, texts.get("arrow", "▾"))

        painter.setFont(bold_font)
        painter.drawText(
            layout["title"],
            Qt.AlignVCenter | Qt.AlignLeft,
            texts.get("title", ""),
        )

        painter.setPen(colors["group_title_muted"])
        painter.setFont(self._base_font)
        painter.drawText(
            layout["count"],
            Qt.AlignVCenter | Qt.AlignRight,
            texts.get("count", ""),
        )

    def _field_box(self, painter, rect, colors, box_height):
        """Draw one rounded action/value/note control box and return its rect."""
        box = _field_box_rect(rect, box_height)
        painter.setBrush(colors["field_brush"])
        painter.setPen(colors["field_border_pen"])
        painter.drawRoundedRect(box, _FIELD_RADIUS, _FIELD_RADIUS)
        return box

    def _draw_body(self, painter, option, fields, rects):
        colors = self._theme_colors(option.palette)
        base_font, bold_font, _fm = self._ensure_font_cache()
        cols = rects["columns"]
        texts = rects.get("texts", {})
        row_metrics = self._row_metrics()

        # 编号：v1.1.33 的 QLabel#stepIndex 是灰色粗体，不带控件框。
        painter.setFont(bold_font)
        painter.setPen(colors["muted"])
        painter.drawText(rects["index_label"], Qt.AlignCenter, texts.get("index", ""))

        # 标记（沿用 20x20 列居中显示单字）
        if fields["marks"]:
            mark_rect = cols["marks"]
            painter.setFont(base_font)
            painter.setPen(colors["text"])
            x = mark_rect.left()
            for mark in fields["marks"]:
                cell = QRect(x, mark_rect.top(), row_metrics.mark_size,
                             mark_rect.height())
                painter.drawText(cell, Qt.AlignCenter, mark)
                x += row_metrics.mark_size + row_metrics.controls_spacing

        painter.setFont(base_font)

        # 动作框：v1.1.33 基准无下拉箭头，文本只取结构化动作名。
        type_box = self._field_box(
            painter, cols["type"], colors, row_metrics.field_box_height
        )
        if type_box.width() > 30:
            type_text = type_box.adjusted(8, 0, -8, 0)
            painter.setPen(colors["text"])
            painter.drawText(
                type_text,
                Qt.AlignVCenter | Qt.AlignLeft,
                texts.get("type", ""),
            )

        # 参数框：空参数绘制 TASK_TYPE_TIPS 的占位文字，不再画摘要分隔符。
        value_box = self._field_box(
            painter, cols["value"], colors, row_metrics.field_box_height
        )
        value_text = value_box.adjusted(8, 0, -8, 0)
        if fields["value"]:
            painter.setPen(colors["text"])
            painter.drawText(
                value_text,
                Qt.AlignVCenter | Qt.AlignLeft,
                texts.get("value", ""),
            )
        elif fields.get("value_placeholder"):
            painter.setPen(colors["placeholder"])
            painter.drawText(
                value_text,
                Qt.AlignVCenter | Qt.AlignLeft,
                texts.get("value_placeholder", ""),
            )

        # 备注框沿用 v1.1.33 的 42%/72px 列位，开关关闭时完全不绘制。
        note_rect = cols.get("note")
        if fields.get("show_note") and note_rect is not None and note_rect.width() > 0:
            note_box = self._field_box(painter, note_rect, colors, row_metrics.note_box_height)
            note_text = note_box.adjusted(8, 0, -8, 0)
            note_value = fields.get("note", "")
            painter.setPen(colors["muted"] if note_value else colors["placeholder"])
            painter.drawText(
                note_text,
                Qt.AlignVCenter | Qt.AlignLeft,
                texts.get("note", ""),
            )

        # 行尾操作区与 editorEvent 共用同一组矩形。v1.1.33 的文字按钮有
        # QSS 1px 圆角框，这里用与字段框同源的 token 绘制；图标按钮保持原样。
        action_texts = rects.get("action_texts", {})
        for key, rect in rects["actions"]:
            style = self._view.style()
            icon = self._action_icon(style, key)
            if icon is None:
                label = action_texts.get(key, "")
                if key == "file":
                    # v1.1.33 的“图”是 ghost QPushButton：无边框、透明底。
                    painter.setPen(colors["button_ghost_text"])
                    painter.drawText(rect, Qt.AlignCenter, label)
                    continue
                # v1.1.33 的“框/测/取/录”是 tonal QPushButton：28px 高、1px 圆角框。
                box = rect.adjusted(0, 1, 0, -1)
                painter.setBrush(colors["tonal_brush"])
                painter.setPen(colors["tonal_border_pen"])
                painter.drawRoundedRect(box, _BUTTON_RADIUS, _BUTTON_RADIUS)
                painter.setPen(colors["button_tonal_text"])
                painter.drawText(box, Qt.AlignCenter, label)
                continue
            button = QStyleOptionButton()
            button.rect = rect
            button.text = ""
            button.state = QStyle.State_Enabled
            if self._hover == (fields["row"], key):
                button.state |= QStyle.State_MouseOver
            if self._pressed == (fields["row"], key):
                button.state |= QStyle.State_Sunken
            button.palette = option.palette
            style.drawControl(QStyle.CE_PushButton, button, painter, self._view)
            pixmap, icon_size = self._action_pixmap(icon, key, style)
            if not pixmap.isNull():
                # REVIEW-20261204-006：按逻辑尺寸居中，不使用 QPixmap 的设备像素
                # 宽度。DPR != 1（如 150%）时 pixmap 设备宽度与逻辑图标尺寸不同，
                # 用设备宽度参与居中会把图标整体推向左上（约 8px），与 v1.1.33
                # 的 QPushButton 居中不一致。
                x = rect.left() + (rect.width() - icon_size) // 2
                y = rect.top() + (rect.height() - icon_size) // 2
                painter.drawPixmap(x, y, pixmap)

    def _action_icon(self, style, key):
        """Return the shared action icon, cached per (key, style)."""
        cache_key = (key, id(style))
        icon = self._icon_sources.get(cache_key)
        if icon is None:
            icon = action_icon(style, key)
            self._icon_sources[cache_key] = icon
        return icon

    def _action_pixmap(self, icon, key, style):
        """Cached icon at Qt's device-independent default button-icon size.

        v1.1.33 real rows let ``QPushButton`` draw gear/trash at
        ``QStyle.PM_ButtonIconSize`` (16 logical px). Reuse that rule instead of
        stretching the glyph to the whole 30 px action rect; return the logical
        size so the caller can center without consulting device pixels.
        """
        style_id = id(style)
        dpr = self._view.viewport().devicePixelRatioF()
        if (
            self._icon_size is None
            or self._icon_size_style != style_id
            or self._icon_dpr != dpr
        ):
            self._icon_size = max(1, style.pixelMetric(QStyle.PM_ButtonIconSize))
            self._icon_size_style = style_id
            self._icon_dpr = dpr
        icon_size = self._icon_size
        cache_key = (key, icon_size, style_id, dpr)
        pixmap = self._icon_cache.get(cache_key)
        if pixmap is None:
            pixmap = icon.pixmap(icon_size, icon_size)
            self._icon_cache[cache_key] = pixmap
        return pixmap, icon_size

    def hit_test(self, pos, option, index, *, whole_group_header=False):
        """Return ``(kind, key, group_id)`` for a lightweight row hit."""

        # Hover/mouse 命中只读缓存；图片状态由绘制外定时器与点击前守卫刷新，
        # 避免鼠标悬停时每次都要 stat 图片文件。
        item, data = self._preview_item_data(index)
        if item is None:
            return None
        row = index.row()
        fields = self._cached_fields(row, item)
        if fields is None:
            fields = self._fields_for(row, item, data)
        rects = self.preview_rects(option, fields)
        for hinfo in rects["headers"]:
            # 组菜单接受标题整帧，左键折叠保留箭头的原命中区域。
            header_hit = hinfo["rect"] if whole_group_header else hinfo["layout"]["toggle"]
            if header_hit.contains(pos):
                return (
                    "group",
                    int(hinfo["header"].get("depth", 1)),
                    str(hinfo["header"].get("id", "")),
                )
        if fields["controls_hidden"]:
            return None
        for key, rect in rects["actions"]:
            if rect.contains(pos):
                return ("action", key, "")
        for name in ("type", "value", "note"):
            rect = rects["columns"].get(name)
            if rect is not None and rect.width() > 0 and rect.contains(pos):
                return ("field", name, "")
        return None

    def editorEvent(self, event, model, option, index):
        if not self.should_preview(index):
            return False
        kind_hit = None
        point = (
            event.position().toPoint()
            if hasattr(event, "position")
            else event.pos()
        )
        if event.type() in (
            QEvent.MouseButtonPress,
            QEvent.MouseButtonRelease,
            QEvent.MouseMove,
        ):
            kind_hit = self.hit_test(point, option, index)
        if event.type() == QEvent.MouseMove:
            row = index.row()
            key = kind_hit[1] if kind_hit is not None else None
            hover = (row, key) if kind_hit is not None else None
            if hover != self._hover:
                self._hover = hover
                self._view.viewport().update()
            return False
        if event.type() == QEvent.MouseButtonPress:
            if kind_hit is None or kind_hit[0] not in ("action", "group"):
                return False
            if event.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier):
                return False
            self._pressed = (index.row(), kind_hit[1])
            if kind_hit[0] == "group":
                self.groupToggleRequested.emit(index.row(), kind_hit[2])
            return True
        if event.type() == QEvent.MouseButtonRelease:
            pressed = self._pressed
            self._pressed = None
            if (
                pressed is not None
                and kind_hit is not None
                and pressed == (index.row(), kind_hit[1])
                and kind_hit[0] == "action"
            ):
                self.actionTriggered.emit(index.row(), kind_hit[1])
                return True
            return pressed is not None
        return False

    def helpEvent(self, event, view, option, index):
        if isinstance(event, QHelpEvent):
            point = event.pos()
            hit = self.hit_test(point, option, index)
            if hit is not None and hit[0] == "action":
                view.setToolTip(_action_tooltip(hit[1]))
                return True
        return super().helpEvent(event, view, option, index)


def _shift_rect(rect, dx, dy):
    return QRect(rect.left() + dx, rect.top() + dy, rect.width(), rect.height())


def _translate_preview_rects(layout, dx, dy):
    """Return absolute rects for one paint without re-running layout/text work.

    ``layout`` is the row-local result cached on the fields object; header
    dicts and elided strings are immutable for the cached size/font, so only
    the geometry is shifted to the row's viewport position.
    """
    if not dx and not dy:
        return layout
    headers = []
    for hinfo in layout["headers"]:
        headers.append(
            {
                "rect": _shift_rect(hinfo["rect"], dx, dy),
                "layout": {
                    name: _shift_rect(rect, dx, dy)
                    for name, rect in hinfo["layout"].items()
                },
                "header": hinfo["header"],
                "texts": hinfo["texts"],
            }
        )
    return {
        "headers": headers,
        "body": _shift_rect(layout["body"], dx, dy),
        "columns": {
            name: _shift_rect(rect, dx, dy)
            for name, rect in layout["columns"].items()
        },
        "actions": [
            (key, _shift_rect(rect, dx, dy))
            for key, rect in layout["actions"]
        ],
        "index_label": _shift_rect(layout["index_label"], dx, dy),
        "texts": layout["texts"],
        "action_texts": layout["action_texts"],
    }


def _action_label(actions, key):
    for item_key, label in actions:
        if item_key == key:
            return label
    return ""


def _action_tooltip(key):
    tips = {
        "file": "选择图片、程序或保存目录",
        "template": "框选屏幕目标并保存为模板",
        "test": "测试当前步骤的图片识别",
        "pick": "选取屏幕坐标、按键、窗口或控件",
        "timeline": "展开或定位输入时序编辑",
        "config": "打开步骤设置",
        "delete": "删除此步骤",
    }
    return tips.get(key, "步骤操作")


def _preview_image_path(type_label, value, owner):
    """Resolve the image file path for the preview test button, or "".

    Applies the same type/coordinate guards as v1.1.33 before touching the
    filesystem; the existence check itself is delegated to the state cache.
    """
    if type_label not in ("左键单击", "左键双击", "右键单击", "鼠标悬停"):
        return ""
    text = str(value or "").strip()
    if not text or _is_simple_coordinate(text):
        return ""
    base_dir = getattr(owner, "base_dir", os.getcwd())
    try:
        return str(resolve_profile_path(text, base_dir) or "")
    except (ValueError, OSError, TypeError):
        return ""


def _preview_image_test_available(type_label, value, owner, state_provider=None):
    """v1.1.33 ``TaskRow.image_test_available`` for the lightweight preview.

    Returns True only for image-type actions whose parameter resolves to an
    existing file. Called once during field preparation (cached with fields);
    never from ``paint``. Coordinates and empty values are rejected before any
    filesystem access. ``state_provider`` lets the delegate use its drawing-
    external state cache instead of stat-ing here.
    """
    path = _preview_image_path(type_label, value, owner)
    if not path:
        return False
    if state_provider is not None:
        return bool(state_provider(path))
    try:
        return os.path.isfile(path)
    except (ValueError, OSError, TypeError):
        return False


def _preview_actions(type_label, value, data, image_test_available=False):
    """Derive the visible action subset from summary fields, not raw payload."""

    actions = []
    unsupported = str(type_label).startswith("当前版本不支持")
    if not unsupported:
        if type_label == "启动程序":
            actions.append(("file", "程"))
        elif "截图" in str(type_label):
            actions.append(("file", "夹"))
        elif any(token in str(type_label) for token in ("单击", "双击", "悬停")):
            actions.append(("file", "图"))
        image_type = any(
            token in str(type_label) for token in ("单击", "双击", "悬停")
        )
        if image_type:
            actions.append(("template", "框"))
            # REVIEW-20261204-006：沿用 v1.1.33 的图片路径解析与存在性判断，
            # 由字段准备阶段算好的 image_test_available 决定（空参数/坐标/
            # 缺失图片均隐藏），paint 阶段只读本结果。
            if image_test_available:
                actions.append(("test", "测"))
        if image_type or any(
            token in str(type_label)
            for token in ("拖拽", "系统按键", "窗口", "控件")
        ):
            pick_label = "取"
            if type_label == "系统按键":
                pick_label = "键"
            elif "窗口" in str(type_label):
                pick_label = "窗"
            elif "控件" in str(type_label):
                pick_label = "控"
            actions.append(("pick", pick_label))
        events = data.get("input_events") if isinstance(data, dict) else None
        if int(data.get("type", 0) or 0) == TASK_TYPE_INPUT_TIMELINE and isinstance(events, list) and events:
            actions.append(("timeline", "录"))
    actions.append(("config", "设"))
    actions.append(("delete", "删"))
    return tuple(actions)


def _is_simple_coordinate(value):
    text = str(value or "").strip()
    if text.count(",") != 1:
        return False
    left, right = (part.strip() for part in text.split(",", 1))
    return left.lstrip("-").isdigit() and right.lstrip("-").isdigit()


def _split_summary(summary):
    """把 "编号．[标记] 动作 | 参数" 拆为 (动作, 参数)。

    标记段 ``[停|组]`` 由 :func:`_summary_marks` 单独提供，必须先从 head 剥离，
    否则动作列会混入 "[组] " 前缀并造成标记重复显示。

    仅按第一个 " | " 拆分，参数内部可能含有 " | "（如多图摘要），保持完整。
    """
    text = str(summary or "").strip()
    head, value = (text.split(" | ", 1) + [""])[:2] if " | " in text else (text, "")
    # head 形如 "15. [组] 点击图片" / "16. [停|组] 等待" / "17. 左键单击"
    # 先去掉编号（首个空白前的 token），再剥离紧随其后的 [..] 标记段。
    rest = head.split(" ", 1)[1] if " " in head else ""
    if rest.startswith("["):
        close = rest.find("]")
        if close >= 0:
            rest = rest[close + 1:].lstrip()
    return rest.strip(), value.strip()


def _summary_marks(summary):
    """从摘要的 [..] 段提取标记列表（停/注/隐/组/断/修）。"""
    text = str(summary or "")
    start = text.find("[")
    end = text.find("]", start + 1)
    if start < 0 or end < 0:
        return []
    inner = text[start + 1:end]
    return [part for part in inner.split("|") if part]
