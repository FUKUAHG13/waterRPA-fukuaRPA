# pyright: reportAttributeAccessIssue=false, reportArgumentType=false, reportOperatorIssue=false, reportIndexIssue=false, reportCallIssue=false
"""Drag-aware, virtualized list used by the workflow editor."""

import contextlib

from PySide6.QtCore import QEvent, QItemSelectionModel, QPersistentModelIndex, QPointF, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QLabel,
    QListWidget,
    QStyleOptionViewItem,
    QWidget,
)

from . import task_row_metrics as row_metrics
from .lifecycle import is_runtime_editing_locked
from .task_list_mixins import DragGestureMixin, VirtualizationMixin
from .task_list_mixins.geometry_probe import RowGeometryProbe
from .task_list_mixins.scroll_preview import StepRowPreviewDelegate
from .task_row_geometry import RowGeometry, geometry_signature


class DropIndicatorOverlay(QWidget):
    """Paint a narrow insertion boundary above materialized task-row widgets."""

    BAND_HEIGHT = 20

    def __init__(self, parent):
        super().__init__(parent)
        self._indicator_y = None
        self._line_width = 6
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.hide()

    @property
    def indicator_y(self):
        return self._indicator_y

    def sync_geometry(self):
        parent = self.parentWidget()
        if parent is None or self._indicator_y is None:
            return False
        self._indicator_y = max(
            7,
            min(int(self._indicator_y), max(7, parent.height() - 8)),
        )
        top = max(0, self._indicator_y - self.BAND_HEIGHT // 2)
        height = min(self.BAND_HEIGHT, max(1, parent.height() - top))
        target = QRect(0, top, parent.width(), height)
        if self.geometry() == target:
            return False
        self.setGeometry(target)
        return True

    @property
    def line_width(self):
        return self._line_width

    def show_at(self, y, line_width=6):
        parent = self.parentWidget()
        if parent is None:
            return False
        target_y = max(7, min(int(y), max(7, parent.height() - 8)))
        target_width = max(4, min(8, int(line_width)))
        unchanged = (
            self._indicator_y == target_y
            and self._line_width == target_width
            and self.isVisible()
        )
        self._indicator_y = target_y
        self._line_width = target_width
        geometry_changed = self.sync_geometry()
        if unchanged and not geometry_changed:
            return False
        if not self.isVisible():
            self.show()
            self.raise_()
        self.update()
        return True

    def clear(self):
        self._indicator_y = None
        self.hide()

    def paintEvent(self, event):
        if self._indicator_y is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        y = self._indicator_y - self.y()
        width = self._line_width
        left = 10
        right = max(left + 1, self.width() - 10)

        painter.setPen(
            QPen(
                QColor(37, 99, 235, 68),
                width + 7,
                Qt.SolidLine,
                Qt.RoundCap,
            )
        )
        painter.drawLine(left, y, right, y)
        painter.setPen(
            QPen(QColor(255, 255, 255, 245), width + 3, Qt.SolidLine, Qt.RoundCap)
        )
        painter.drawLine(left, y, right, y)
        painter.setPen(
            QPen(
                QColor(37, 99, 235, 250),
                width,
                Qt.SolidLine,
                Qt.RoundCap,
            )
        )
        painter.drawLine(left, y, right, y)


class DraggableListWidget(DragGestureMixin, VirtualizationMixin, QListWidget):
    VIRTUALIZATION_THRESHOLD = 80
    VIRTUAL_BUFFER_ROWS = 8
    VIRTUAL_REFRESH_INTERVAL_MS = 50
    BASE_ROW_HEIGHT = row_metrics.BASE_ROW_HEIGHT
    MANUAL_DRAG_UPDATE_NS = 33_000_000
    AUTO_SCROLL_INTERVAL_MS = 40
    AUTO_SCROLL_MARGIN = 36

    def __init__(self, parent=None):
        super().__init__(parent)
        # v1.1.20：滚动期同版式预览委托。只对未物化空行绘制，已有控件的行
        # 仍由 itemWidget 覆盖；委托只读、无定时器，随本列表销毁。
        self._preview_delegate = StepRowPreviewDelegate(self)
        self._preview_delegate.actionTriggered.connect(self._on_preview_action)
        self._preview_delegate.groupToggleRequested.connect(
            self._on_preview_group_toggle
        )
        self.setItemDelegate(self._preview_delegate)
        # FR-SCROLL-20261204-001：主列表从初始化起统一按像素滚动。此前普通
        # 列表沿用 Qt 默认 ScrollPerItem，仅展开行内时序面板时临时切换，关闭
        # 又 resetVerticalScrollMode() 退回逐项；组首行高随共享度量（v1.1.38
        # 为 84px，005 恢复紧凑行距后为 74px）时一格即跳过整行逻辑像素。
        # 普通列表与时序面板共用同一滚动单位。
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        # FR-INLINE-20261204-003：编辑只由字段命中的真实点击显式打开，禁用
        # Qt 默认双击/F2 触发，避免 createEditor 收到无字段上下文的裸编辑请求。
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setDragDropMode(QAbstractItemView.DragOnly)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDropIndicatorShown(False)
        self.setAcceptDrops(False)
        self.viewport().setAcceptDrops(False)
        # Dragging is managed by an explicit gesture state machine in
        # mousePressEvent/mouseMoveEvent. Disabling Qt's built-in drag stops
        # ExtendedSelection from treating a press-drag as a drag-select.
        self.setDragEnabled(False)
        self.drop_line_row = None
        self.drop_line_after = False
        self.drop_indicator = DropIndicatorOverlay(self.viewport())
        self._drop_indicator_key = None
        self._virtual_refreshing = False
        self._last_target_materialized = set()
        # INVARIANT（FR-SCROLL-20261203-001）：真实控件绑定记录只登记当前
        # itemWidget 挂载项，按 Python 项对象身份定位；重排/折叠后由
        # QPersistentModelIndex 解析行号。激活集合只包含显式进入编辑的项，
        # 视口扫描不再把选中或可见当作物化理由。
        self._bound_row_items: dict[int, QPersistentModelIndex] = {}
        self._activated_row_items: dict[int, QPersistentModelIndex] = {}
        # DESIGN（v1.1.19）：滚动条滑块拖动期用轻量摘要占位替代同步新建完整
        # TaskRow；按下时冻结目标集合保证快速往返可复用，松开后按最终视口补齐。
        # 与手动拖拽占位 _drag_placeholder_items 互斥，避免两套 item.setText 交叉覆盖。
        self._slider_dragging = False
        self._scroll_placeholder_items = []  # [(row, item, original_text), ...] 仅记录本列表安装的占位
        # 拖动期冻结语义复用 _last_target_materialized（按下后不推进，松手重算），
        # 不另立集合，避免两套快照不一致。
        # 有界计数器：仅供测试/基准读取，不参与业务判断。
        self._virtual_geometry_queries = 0
        self._virtual_item_accesses = 0
        self._timeline_editor_index = QPersistentModelIndex()
        self._drag_placeholder_items = []
        self._drag_active = False
        self._drag_source_row = None
        self._drop_line_width = 4
        self._drag_pending_pos = None
        self._drag_last_update_ns = 0
        self._drag_autoscroll_timer = QTimer(self)
        self._drag_autoscroll_timer.setInterval(
            self.AUTO_SCROLL_INTERVAL_MS
        )
        self._drag_autoscroll_timer.timeout.connect(
            self._auto_scroll_manual_drag
        )
        self.drag_source_badge = QLabel(self.viewport())
        self.drag_source_badge.setObjectName("taskDragSourceBadge")
        self.drag_source_badge.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.drag_source_badge.hide()
        self._virtual_row_height = self.BASE_ROW_HEIGHT
        self._virtual_min_row_height = row_metrics.MIN_ROW_HEIGHT
        self._virtual_group_header_height = row_metrics.GROUP_HEADER_HEIGHT
        # REVIEW-20261205-001：item 高度与预览倍率随行容器度量一起维护。
        self._virtual_item_height = self.BASE_ROW_HEIGHT
        self._virtual_scale = 1.0
        # REVIEW-20261205-002：预览与真实行共用的实测几何；按
        # geometry_signature 失效，测量走列表内真实行的物化/去物化路径。
        self._row_geometry: RowGeometry | None = None
        self._geometry_signature: tuple | None = None
        self._geometry_probing = False
        self._geometry_probe = RowGeometryProbe()
        self._virtual_refresh_timer = QTimer(self)
        self._virtual_refresh_timer.setSingleShot(True)
        self._virtual_refresh_timer.timeout.connect(self.refresh_virtual_widgets)
        # v1.1.19：松手补齐定时器（等滚动范围重算稳定后执行），作为成员持有
        # 以避免单次回调被回收；随宿主销毁自动停止。
        self._virtual_release_timer = QTimer(self)
        self._virtual_release_timer.setSingleShot(True)
        self._virtual_release_timer.timeout.connect(self._deferred_complete_release)
        # DESIGN: incremental materialized-row counter.  Updated in
        # refresh_virtual_widgets (+1 per restore, -1 per removeItemWidget)
        # so materialized_row_count() is O(1) during continuous scrolling.
        # Invalidated (set to None) when the item count changes, because
        # external code (ensure_task_item_widget) can materialize widgets
        # without notifying this class; the next call falls back to a full
        # scan and re-establishes the baseline.
        self._materialized_count: int | None = None
        self._materialized_count_items: int = -1
        self._selection_anchor_row = None
        self._press_button = None
        self._press_pos = None
        self._press_row = None
        self._press_field_hit = None
        self._press_on_control = False
        self._press_modifiers = Qt.NoModifier
        self._press_was_selected = False
        self._gesture = None
        self.verticalScrollBar().valueChanged.connect(
            lambda _value: self.schedule_virtual_refresh()
        )
        # FR-INLINE-20261204-003：逐像素滚动时让字段编辑器跟随同一行的委托矩形。
        self.verticalScrollBar().valueChanged.connect(
            lambda _value: self._preview_delegate.sync_inline_editor_geometry()
        )
        # v1.1.19：滑块按下/移动/释放驱动轻量摘要占位与松手补齐。
        scroll_bar = self.verticalScrollBar()
        scroll_bar.sliderPressed.connect(self._on_slider_pressed)
        scroll_bar.sliderMoved.connect(self._on_slider_moved)
        scroll_bar.sliderReleased.connect(self._on_slider_released)
        # 滚动范围重算（如松手后 max 88→87）会改变最终视口；安排一次合并刷新
        # 按稳定后的值补齐，避免松手瞬间 value 中间态漏行。
        scroll_bar.rangeChanged.connect(
            lambda _min, _max: self.schedule_virtual_refresh()
        )
        self.model().modelAboutToBeReset.connect(self.close_timeline_editor)
        # v1.1.20：切换方案（模型重置）时复位滚动拖动状态与预览缓存。
        self.model().modelAboutToBeReset.connect(self._reset_scroll_preview_state)
        self.model().modelAboutToBeReset.connect(self._clear_row_bindings)
        self.model().rowsAboutToBeRemoved.connect(self._close_removed_timeline_editor)

    def selected_row_indexes(self):
        return [row for row in range(self.count()) if self.item(row).isSelected()]

    # ------------------------------------------------------------------
    # REVIEW-20261205-002：预览与真实行共用的实测几何
    # ------------------------------------------------------------------
    def current_geometry_signature(self) -> tuple:
        application = QApplication.instance()
        font = application.font() if application is not None else QFont()
        stylesheet = application.styleSheet() if application is not None else ""
        theme_mode = (
            str(application.property("_fukua_theme_mode") or "")
            if application is not None else ""
        )
        return geometry_signature(
            getattr(self, "_virtual_scale", 1.0), theme_mode, font, stylesheet
        )

    def invalidate_row_geometry(self) -> None:
        self._row_geometry = None
        self._geometry_signature = None

    def row_geometry(self) -> RowGeometry | None:
        """返回当前倍率的实测几何；缺失时触发一次列表内测量。"""
        return self.ensure_row_geometry()

    def cached_row_geometry(self) -> RowGeometry | None:
        """读取已发布几何，绘制和命中时不临时物化行。"""
        return self._row_geometry

    def ensure_row_geometry(self) -> RowGeometry | None:
        if self._geometry_probing:
            return self._row_geometry
        signature = self.current_geometry_signature()
        if self._row_geometry is not None and self._geometry_signature == signature:
            return self._row_geometry
        self._geometry_probing = True
        try:
            geometry = self._geometry_probe.measure(self)
        finally:
            self._geometry_probing = False
        if geometry is None:
            return None
        self._row_geometry = geometry
        self._geometry_signature = signature
        self._apply_geometry_heights(geometry)
        delegate = getattr(self, "_preview_delegate", None)
        if delegate is not None and hasattr(delegate, "invalidate"):
            delegate.invalidate()
        self.viewport().update()
        return geometry

    def _apply_geometry_heights(self, geometry: RowGeometry) -> None:
        """行容器/item 高度取实测值，其余（分组头）保持既有来源。"""
        self._virtual_row_height = max(1, int(geometry.row_container_height))
        self._virtual_item_height = max(
            self._virtual_row_height, int(geometry.item_height)
        )

    # ------------------------------------------------------------------
    # FR-SCROLL-20261203-001/002：实际绑定与显式激活记录
    # ------------------------------------------------------------------
    def _prune_recorded_rows(self, records, *, require_widget):
        """Remove stale records and return their current physical rows."""

        rows = set()
        for key, index in list(records.items()):
            if not index.isValid() or index.model() is not self.model():
                records.pop(key, None)
                continue
            row = index.row()
            item = self.item(row)
            if item is None or self.row(item) != row:
                records.pop(key, None)
                continue
            if require_widget and self.itemWidget(item) is None:
                records.pop(key, None)
                continue
            rows.add(row)
        return rows

    def register_bound_row(self, item):
        """Record a row whose ``itemWidget`` is genuinely attached."""

        if item is None or self.itemWidget(item) is None:
            return
        index = self.indexFromItem(item)
        if index.isValid():
            self._bound_row_items[id(item)] = QPersistentModelIndex(index)

    def unregister_bound_row(self, item):
        if item is not None:
            self._bound_row_items.pop(id(item), None)
            self._activated_row_items.pop(id(item), None)

    def mark_row_active(self, item):
        """Pin an explicitly activated row as a materialization target."""

        if item is None:
            return
        index = self.indexFromItem(item)
        if index.isValid():
            self._activated_row_items[id(item)] = QPersistentModelIndex(index)

    def unmark_row_active(self, item):
        if item is not None:
            self._activated_row_items.pop(id(item), None)

    def bound_rows(self):
        """Current physical rows with a live itemWidget (bounded by design)."""

        return self._prune_recorded_rows(self._bound_row_items, require_widget=True)

    def activated_rows(self):
        """Rows explicitly activated for editing; stale pins are discarded."""

        return self._prune_recorded_rows(
            self._activated_row_items, require_widget=True
        )

    def _clear_row_bindings(self):
        self._bound_row_items.clear()
        self._activated_row_items.clear()

    def takeItem(self, row):
        """Remove one row and drop preview cache for the deleted item.

        B-02：行尾删除按钮走 ``takeItem``，不经过 dataChanged；必须立即
        清掉该行的字段/图片路径，否则周期定时器会继续 stat 已删除行的图片。
        """
        item = super().takeItem(row)
        delegate = self.itemDelegate()
        prune = getattr(delegate, "prune_stale_fields", None)
        if callable(prune):
            prune()
        return item

    def _preview_hit(self, pos, *, whole_group_header=False):
        item = self.itemAt(pos)
        if item is None or self.itemWidget(item) is not None:
            return None
        index = self.indexFromItem(item)
        delegate = self.itemDelegate()
        if not hasattr(delegate, "hit_test"):
            return None
        option = QStyleOptionViewItem()
        option.rect = self.visualRect(index)
        option.palette = self.palette()
        return delegate.hit_test(pos, option, index, whole_group_header=whole_group_header)

    def group_id_at_viewport_position(self, pos):
        """Read the group id under ``pos`` without activating/materializing."""

        item = self.itemAt(pos)
        if item is None:
            return ""
        widget = self.itemWidget(item)
        if widget is not None:
            getter = getattr(widget, "group_id_at_position", None)
            if callable(getter):
                return str(getter(widget.mapFrom(self.viewport(), pos)) or "")
        hit = self._preview_hit(pos, whole_group_header=True)
        if hit is not None and hit[0] == "group":
            return str(hit[2] or "")
        return ""

    def _dispatch_preview_editor_event(self, event, index):
        """Forward a real viewport event to the lightweight-row delegate.

        INVARIANT：只有未物化行才进入这里；物化行的按钮仍走原生 QWidget 事件。
        委托自行完成同一行同一命中的按下/释放配对，因此不会重复分发。
        """

        if not index.isValid():
            return False
        delegate = self.itemDelegate()
        editor_event = getattr(delegate, "editorEvent", None)
        if not callable(editor_event):
            return False
        option = QStyleOptionViewItem()
        option.rect = self.visualRect(index)
        option.palette = self.palette()
        return bool(editor_event(event, self.model(), option, index))

    def activate_row(self, item, field=None):
        """Activate one lightweight row and focus the requested field."""

        if item is None:
            return None
        # FR-INLINE-20261204-003：字段点击不再挂载完整 TaskRow。未物化行只在
        # 命中的字段矩形上打开原位编辑器，整行继续由同一委托绘制，行高、列
        # 边界与行尾按钮位置进入/退出编辑前后完全一致。
        if field is not None and self.itemWidget(item) is None:
            owner = self.window()
            if is_runtime_editing_locked(owner):
                return None
            self.setCurrentItem(item)
            return self._open_inline_field_editor(item, field)
        # SAFETY：activate 只负责把一个真实控件挂到目标行；是否允许编辑由各
        # 调用入口的运行锁判断（调试/只读查看在运行时仍可定位）。
        owner = self.window()
        self.mark_row_active(item)
        ensure = getattr(owner, "ensure_task_item_widget", None)
        widget = ensure(item) if callable(ensure) else self.itemWidget(item)
        if widget is None:
            return None
        self.setCurrentItem(item)
        if field == "type":
            combo = getattr(widget, "type_combo", None)
            if combo is not None:
                combo.setFocus()
                combo.showPopup()
        elif field == "value":
            value = getattr(widget, "value_input", None)
            if value is not None:
                value.setFocus()
                value.selectAll()
        elif field == "note":
            # FR-NOTE-20261204-001：第一次点击轻量行备注区即物化目标行并聚焦
            # 备注输入框。note_display 在关闭显示时被 set_note_display_visible
            # 隐藏，但备注区此时也不绘制、不命中，故不会走到这里。
            note = getattr(widget, "note_display", None)
            if note is not None:
                note.setFocus()
                note.selectAll()
        self.schedule_virtual_refresh()
        return widget

    def _open_inline_field_editor(self, item, field):
        """Ask the shared preview delegate for a field-scoped inline editor."""

        if item is None or is_runtime_editing_locked(self.window()):
            return None
        delegate = self.itemDelegate()
        opener = getattr(delegate, "open_field_editor", None)
        if not callable(opener):
            return None
        if not opener(self.indexFromItem(item), field):
            return None
        return delegate.active_field_editor()

    def _on_preview_action(self, row, action):
        item = self.item(row)
        if item is None:
            return
        owner = self.window()
        if is_runtime_editing_locked(owner):
            return
        # B-02：点击前再次确认图片可用；缺失时刷新状态并留在轻量行，
        # 不物化完整 TaskRow，也不触发识别。
        if action == "test":
            delegate = self.itemDelegate()
            check = getattr(delegate, "refresh_image_state_for_row", None)
            if callable(check) and not check(row):
                return
        widget = self.activate_row(item)
        if widget is None:
            return
        callbacks = {
            "file": "select_file",
            "template": "start_template_capture",
            "test": "test_image_recognition",
            "pick": "handle_pick_button",
            "timeline": "open_timeline_recording",
            "config": "open_custom_config",
        }
        if action == "delete":
            delete = getattr(owner, "del_row", None)
            if callable(delete):
                delete(widget)
            return
        callback = getattr(widget, callbacks.get(action, ""), None)
        if callable(callback):
            callback()

    def _on_preview_group_toggle(self, row, group_id):
        if not group_id:
            return
        owner = self.window()
        if is_runtime_editing_locked(owner):
            return
        editor = getattr(owner, "workflow_editor", None)
        toggle = getattr(editor, "toggle_group_collapsed", None)
        if callable(toggle):
            toggle(group_id)

    def active_timeline_editor_item(self):
        index = self._timeline_editor_index
        return self.item(index.row()) if index.isValid() else None

    def pin_timeline_editor(self, item):
        self._timeline_editor_index = QPersistentModelIndex(self.indexFromItem(item))
        # 展开项可能高于视口，逐像素滚动才能到达底部的应用与取消。
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.schedule_virtual_refresh()

    def close_timeline_editor(self):
        item = self.active_timeline_editor_item()
        if item is None:
            return
        # 锚点可能已经换了行号，按关闭时的位置交回虚拟化回收。
        self._last_target_materialized.add(self.row(item))
        self.unmark_row_active(item)
        self._timeline_editor_index = QPersistentModelIndex()
        widget = self.itemWidget(item)
        if widget is not None:
            widget.detach_timeline_editor()
        # FR-SCROLL-20261204-001：关闭行内时序面板后重申逐像素，避免回到
        # Qt 默认逐项模式导致跨组标题时滑块一格跳过整组首行像素。
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.schedule_virtual_refresh()

    def _close_removed_timeline_editor(self, _parent, first, last):
        if self._timeline_editor_index.isValid() and first <= self._timeline_editor_index.row() <= last:
            self.close_timeline_editor()

    def close_and_detach_row_widget(self, row):
        """Close a row's config dialog and detach its widget before takeItem.

        SAFETY (FR-20260809-1101): ``QListWidget.takeItem`` unbinds the row
        widget from its item (the widget survives as an orphan on the viewport,
        and re-inserting the item does not restore the binding).  Reordering
        paths (drag commit / move up-down) must therefore close the config
        dialog and hide+deleteLater the detached widget, mirroring the delete
        path in ``workflow_step_edit``.  Otherwise a NonModal dialog bound to
        the orphan row keeps accepting edits that are silently written to a row
        no longer shown in the list.
        """
        if not (0 <= row < self.count()):
            return
        item = self.item(row)
        if item is None:
            return
        widget = self.itemWidget(item)
        if widget is None:
            return
        if item is self.active_timeline_editor_item():
            self.close_timeline_editor()
        try:
            close = getattr(widget, "close_config_dialog", None)
            if callable(close):
                close()
        except RuntimeError:
            pass  # C++ object already deleted; nothing left to close.
        # 与 virtualization 去物化路径一致：分离前把行数据写回 item，避免
        # item 的 UserRole 数据与已分离的 widget 脱节。
        try:
            data = widget.get_data()
            summary = widget.drag_summary()
        except RuntimeError:
            data = None
            summary = None
        if data is not None:
            item.setData(Qt.UserRole, data)
        if summary is not None:
            item.setData(Qt.UserRole + 1, summary)
        self.removeItemWidget(item)
        self.unregister_bound_row(item)
        # INVARIANT: removeItemWidget 不经过 refresh_virtual_widgets 的计数更新
        # 路径，必须显式失效 materialized 计数器，否则 materialized_row_count()
        # 高估（实测偏差 +1，违反 __init__ 中 DESIGN 注释声明的计数契约）。
        self._materialized_count = None
        self._materialized_count_items = -1
        with contextlib.suppress(RuntimeError):
            widget.hide()
        with contextlib.suppress(RuntimeError):
            widget.deleteLater()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.drop_indicator.sync_geometry()
        self._position_drag_source_badge()
        self.schedule_virtual_refresh()

    def closeEvent(self, event):
        self._release_viewport_grab()
        self._reset_scroll_preview_state()
        super().closeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.schedule_virtual_refresh()

    def keyPressEvent(self, event):
        if self._drag_active and event.key() == Qt.Key_Escape:
            self.cancel_manual_drag()
            event.accept()
            return
        owner = self.window()
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_F2):
            if is_runtime_editing_locked(owner):
                event.accept()
                return
            item = self.currentItem()
            widget = self.activate_row(item)
            opener = getattr(widget, "open_custom_config", None)
            if callable(opener):
                opener()
                event.accept()
                return
        if event.modifiers() & Qt.ControlModifier:
            shortcut_methods = {
                Qt.Key_C: "copy_selected_row",
                Qt.Key_X: "cut_selected_row",
                Qt.Key_V: "paste_row_after_selected",
                Qt.Key_Z: "undo_task_change",
                Qt.Key_Y: "redo_task_change",
                Qt.Key_D: "insert_row_before_selected",
            }
            callback = getattr(owner, shortcut_methods.get(event.key(), ""), None)
            if callable(callback):
                callback()
                event.accept()
                return
        if event.modifiers() == Qt.ControlModifier and event.key() in (
            Qt.Key_Up,
            Qt.Key_Down,
        ):
            move = getattr(owner, "move_selected_task", None)
            if callable(move) and move(-1 if event.key() == Qt.Key_Up else 1):
                event.accept()
                return
        super().keyPressEvent(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return
        self._press_button = event.button()
        self._press_pos = self._event_pos(event)
        self._press_modifiers = event.modifiers()
        self._press_was_selected = False
        item = self.itemAt(self._press_pos)
        self._press_row = self.row(item) if item is not None else None
        self._press_on_control = self._hit_control(self._press_pos)
        self._press_field_hit = None
        if self._press_modifiers & (Qt.ControlModifier | Qt.ShiftModifier):
            self._gesture = "modifier"
            super().mousePressEvent(event)
            return
        # FR-SCROLL-20261203-001/002：轻量行没有 QWidget 子控件，普通点击
        # 不会经过 Qt 原生按钮派发。此处把 action/group 命中交给委托的
        # editorEvent，由它维持按下状态并在释放时只发一次信号；Ctrl/Shift
        # 已在上面保持原生多选，不进入控制区动作。
        preview_hit = self._preview_hit(self._press_pos)
        if preview_hit is not None and preview_hit[0] in ("action", "group"):
            self._gesture = "preview-control"
            self._dispatch_preview_editor_event(event, self.indexFromItem(item))
            event.accept()
            return
        if preview_hit is not None and preview_hit[0] == "field":
            self._press_field_hit = preview_hit
        if self._press_on_control:
            self._gesture = "control"
            super().mousePressEvent(event)
            return
        if self._press_row is None:
            # Empty area: defer the rubber-band until the drag threshold is
            # crossed, so tiny slides don't churn selection and burn CPU.
            self._gesture = "box-pending"
            event.accept()
            return
        # Press on a row body. Windows-folder behaviour:
        #  - a press on an already-selected step starts a MOVE of the
        #    selection once the drag threshold is crossed;
        #  - a press on an unselected step (or a step outside the current
        #    selection) starts a rubber-band box-select instead, and a plain
        #    click without dragging selects just that step on release.
        self._press_was_selected = bool(item.isSelected())
        if self._press_was_selected:
            self._gesture = "pending"
        else:
            self._gesture = "box-pending"
        event.accept()
        # Grabbing the viewport is deferred to _begin_manual_drag when the
        # drag threshold is actually crossed.  Grabbing here on every press
        # leaves a second grab that never has a matching release, risking a
        # permanent input lock if the window loses focus mid-gesture.

    def mouseMoveEvent(self, event):
        if self._drag_active:
            if event.buttons() & Qt.LeftButton:
                self._update_manual_drag(self._event_pos(event))
            else:
                self._finish_manual_drag(
                    commit=True,
                    pos=self._event_pos(event),
                )
            event.accept()
            return
        if self._gesture in ("modifier", "control", "box"):
            super().mouseMoveEvent(event)
            return
        if self._gesture == "preview-control":
            item = self.item(self._press_row) if self._press_row is not None else None
            if item is not None:
                self._dispatch_preview_editor_event(
                    event, self.indexFromItem(item)
                )
            event.accept()
            return
        if self._gesture == "box-pending":
            pos = self._event_pos(event)
            if event.buttons() & Qt.LeftButton and (
                self._press_pos - pos
            ).manhattanLength() >= QApplication.startDragDistance():
                # Begin the native rubber-band box-select from the threshold
                # point; tiny slides before this did nothing.
                self._gesture = "box"
                # The move event carries NoButton (buttons() holds LeftButton),
                # but Qt's rubber-band only starts on a LeftButton press, so
                # synthesize the press with the correct button. Start the band
                # at the original press point so it spans the full drag.
                replay = QMouseEvent(
                    QEvent.MouseButtonPress,
                    QPointF(self._press_pos),
                    self._press_pos,
                    Qt.LeftButton,
                    event.buttons(),
                    event.modifiers(),
                )
                super().mousePressEvent(replay)
                super().mouseMoveEvent(event)
            return
        if self._gesture == "pending":
            pos = self._event_pos(event)
            if event.buttons() & Qt.LeftButton and (
                self._press_pos - pos
            ).manhattanLength() >= QApplication.startDragDistance():
                item = self.item(self._press_row)
                if item is not None and not item.isSelected():
                    self.clearSelection()
                    item.setSelected(True)
                    self.setCurrentRow(
                        self._press_row, QItemSelectionModel.NoUpdate
                    )
                self._begin_manual_drag(self._press_row)
                self._gesture = None
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_active:
            self._finish_manual_drag(
                commit=event.button() == Qt.LeftButton,
                pos=self._event_pos(event),
            )
            event.accept()
            return
        if self._gesture in ("modifier", "control", "box"):
            super().mouseReleaseEvent(event)
            self._gesture = None
            return
        if self._gesture == "preview-control":
            item = self.item(self._press_row) if self._press_row is not None else None
            if item is not None:
                self._dispatch_preview_editor_event(
                    event, self.indexFromItem(item)
                )
            self._gesture = None
            event.accept()
            return
        if self._gesture == "box-pending":
            if not (event.buttons() & Qt.LeftButton):
                # The drag never crossed the threshold, so the native rubber
                # band never started. Treat it as a plain click:
                #  - empty area -> clear the selection;
                #  - a step row   -> select just that step (Windows-folder).
                if self._press_row is not None:
                    item = self.item(self._press_row)
                    if item is not None:
                        self.clearSelection()
                        item.setSelected(True)
                        self.setCurrentItem(item, QItemSelectionModel.ClearAndSelect)
                else:
                    self.clearSelection()
                    self.setCurrentItem(None)
                hit = self._press_field_hit
                release_hit = self._preview_hit(self._event_pos(event))
                if (
                    hit is not None
                    and hit[0] == "field"
                    and hit == release_hit
                    and self.item(self._press_row) is item
                ):
                    self._open_inline_field_editor(item, hit[1])
            self._gesture = None
            event.accept()
            return
        if self._gesture == "pending":
            # Below the drag threshold: treat as a plain click selection.
            with contextlib.suppress(RuntimeError):
                self.viewport().releaseMouse()
            if (
                self._press_row is not None
                and 0 <= self._press_row < self.count()
            ):
                item = self.item(self._press_row)
                self.clearSelection()
                item.setSelected(True)
                self.setCurrentItem(item, QItemSelectionModel.ClearAndSelect)
                hit = self._press_field_hit
                release_hit = self._preview_hit(self._event_pos(event))
                if (
                    hit is not None
                    and hit[0] == "field"
                    and hit == release_hit
                    and self.item(self._press_row) is item
                ):
                    self._open_inline_field_editor(item, hit[1])
            self._gesture = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _release_activation_without_keep(self):
        """Drop explicit activation once focus/dialog/picker/editor no longer needs it."""

        focus = QApplication.focusWidget()
        for key, index in list(self._activated_row_items.items()):
            if not index.isValid():
                self._activated_row_items.pop(key, None)
                continue
            row = index.row()
            item = self.item(row)
            widget = self.itemWidget(item) if item is not None else None
            if widget is None:
                self._activated_row_items.pop(key, None)
                continue
            dialog = getattr(widget, "config_dialog", None)
            picker = getattr(widget, "coordinate_picker", None)
            keeps = bool(
                (focus is not None and (focus is widget or widget.isAncestorOf(focus)))
                or (dialog is not None and dialog.isVisible())
                or (picker is not None and picker.isVisible())
                or item is self.active_timeline_editor_item()
            )
            try:
                keeps = keeps or bool(
                    hasattr(widget, "timeline_editor")
                    and widget.timeline_editor is not None
                )
            except RuntimeError:
                keeps = False
            if not keeps:
                self._activated_row_items.pop(key, None)
                self.schedule_virtual_refresh()

    def focusOutEvent(self, event):
        if getattr(self, "_drag_active", False):
            self.cancel_manual_drag()
        self._release_activation_without_keep()
        super().focusOutEvent(event)

    def hideEvent(self, event):
        if getattr(self, "_drag_active", False):
            self.cancel_manual_drag()
        self._release_viewport_grab()
        self._reset_scroll_preview_state()
        super().hideEvent(event)

    def _reset_scroll_preview_state(self):
        """关闭/隐藏/切方案时复位滚动拖动状态与预览缓存（无副作用外溢）。

        防止窗口在拖滚动条期间被隐藏后列表卡在拖动分支、永不补齐；同时清理
        委托只读缓存与补齐定时器，避免失效控件上的延迟回调。
        """
        self._slider_dragging = False
        release_timer = getattr(self, "_virtual_release_timer", None)
        if release_timer is not None:
            release_timer.stop()
        clear = getattr(self, "_clear_scroll_placeholders", None)
        if callable(clear):
            clear()
        delegate = getattr(self, "_preview_delegate", None)
        if delegate is not None:
            discard = getattr(delegate, "discard_inline_editor", None)
            if callable(discard):
                discard()
            if hasattr(delegate, "invalidate"):
                delegate.invalidate()

    def paintEvent(self, event):
        self._paint_list(event)

    def _paint_list(self, event):
        super().paintEvent(event)
        if self.count() == 0:
            painter = QPainter(self.viewport())
            painter.setRenderHint(QPainter.TextAntialiasing, True)
            font = QFont(self.font())
            font.setPointSizeF(max(10.0, font.pointSizeF() + 1.0))
            font.setWeight(QFont.DemiBold)
            painter.setFont(font)
            painter.setPen(QColor(152, 162, 179))
            painter.drawText(self.viewport().rect(), Qt.AlignCenter, "暂无步骤")
            return

    def startDrag(self, supported_actions):
        # Kept as the public entry point used by tests and any external caller.
        # Real user drags go through the gesture state machine in
        # mouseMoveEvent, which calls _begin_manual_drag directly. Qt never
        # invokes this itself because setDragEnabled(False) is set in __init__.
        del supported_actions
        self._begin_manual_drag(self.currentRow())
