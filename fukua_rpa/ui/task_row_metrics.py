# pyright: reportAttributeAccessIssue=false
"""正常步骤行的共享布局度量（滚动预览与实际行共用的唯一依据）。

抽取自基线提交 ``1ba6f11`` 的 ``task_row_view.py`` / ``presentation.py``，
常量取值与原始代码逐项一致；``tests/test_task_row_metrics_contract.py``
以基线 golden 值锁定，防止抽取时抄错造成两套几何漂移。

REVIEW-20261205-001 / DEFECT-20261205-001：新增 :func:`scaled_metrics`，
按当前界面倍率返回同一组完整度量。100% 时逐项等于模块常量（预览与真实行
现状不变）；高倍率时由真实控件的实测尺寸派生字段框、行容器与行尾按钮，
避免预览按 100% 常量绘制、真实行又被固定行高裁剪。
"""

from dataclasses import dataclass

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QFontMetrics

# --- 行高单一来源（FR-LAYOUT-20261204-002 / REVIEW-20261204-005）---
# 主列表虚拟行、真实 TaskRow.sizeHint 与预览委托都引用这三个常量。
# 005 按 v1.1.33 TaskRow.setMinimumHeight(42) 恢复紧凑行距，仍保持单一来源。
BASE_ROW_HEIGHT = 42
GROUP_HEADER_HEIGHT = 32
MIN_ROW_HEIGHT = 42

# --- 基线 golden 常量（来源：基线 task_row_view.py / presentation.py）---
# 正文控件行 QHBoxLayout contentsMargins(8, 5, 7, 5) / spacing(6)
CONTROLS_MARGIN_LEFT = 8
CONTROLS_MARGIN_TOP = 5
CONTROLS_MARGIN_RIGHT = 7
CONTROLS_MARGIN_BOTTOM = 5
CONTROLS_SPACING = 6

# 分组头 QHBoxLayout contentsMargins(8 + depth*14, 3, 8, 3) / spacing(6)
HEADER_MARGIN_LEFT_BASE = 8
HEADER_MARGIN_DEPTH_STEP = 14
HEADER_MARGIN_TOP = 3
HEADER_MARGIN_RIGHT = 8
HEADER_MARGIN_BOTTOM = 3
HEADER_SPACING = 6
HEADER_TOGGLE_SIZE = 24

# 标记列固定 20x20；动作列 minWidth 130；按钮列 30；编号列 BASE_WIDTH 32 + 12 padding
MARK_SIZE = 20
TYPE_MIN_WIDTH = 130
ACTION_BUTTON_WIDTH = 30
INDEX_BASE_WIDTH = 32
INDEX_PADDING = 12

# presentation 控件缩进：layout.setContentsMargins(8 + depth*10, 5, 7, 5)
CONTROL_DEPTH_STEP = 10

# 正文可见列（正常行自左向右）：编号 + 标记(修/停/断) + 动作 + 参数 + 右侧操作区。
# 右侧操作区的按钮数量取基线行视图的可见集合，用于计算留白宽度。
RIGHT_ACTION_BUTTONS = 6  # 图/框/测/取/齿轮/删除（"展开录制"按数据条件显示，此处不计）

# 参数列最少保留的可读宽度（低于此值时优先压缩标记显示，见 delegate）
VALUE_MIN_WIDTH = 40

# 步骤备注列（FR-NOTE-20261204-001）：与真实 TaskRow._sync_note_column_width
# 及 note_display.minimumWidth 同源。开启备注时 value 固定为 max(180, 42% 行宽)，
# note 占其后的剩余空间，最少 72px；关闭时注记为 0 宽，不改变既有列分配。
NOTE_VALUE_RATIO = 0.42
NOTE_VALUE_MIN_WIDTH = 180
NOTE_MIN_WIDTH = 72

# v1.1.33 预览控件框高度：type/value 与 note 在 100% 下同为 30。
FIELD_BOX_HEIGHT = 30
NOTE_BOX_HEIGHT = 30

# 行尾按钮分组（REVIEW-20261205-001 / B25 实测）：文字/设置按钮与
# 小按钮（删除/测试）在 150% 下的真实尺寸不同，预览命中区必须分别匹配。
_TEXT_BUTTON_KEYS = frozenset({"file", "template", "pick", "config", "timeline"})
_SMALL_BUTTON_KEYS = frozenset({"delete", "test"})

# 真实控件在 150% 下的实测目标（B22/B23/B25）。预览按同一目标派生，
# 不按线性 1.5× 写死，也不改变 100% 的既有几何。
_TEXT_BUTTON_BASE_WIDTH = 32
_INDEX_LABEL_BASE_HEIGHT = 26


def _scaled_metric(value, scale):
    """纯数值度量：整数舍入，避免 7.5/10.5/4.5 进入几何。"""
    return max(1, int(round(float(value) * float(scale))))


def _double_scaled_control(value, scale):
    """真实控件高度/宽度的两段式放大（QSS 度量后再次应用控件几何）。

    应用倍率同时作用于样式表像素长度与显式控件约束：150% 下 30px 字段框
    先被 QSS 放大到 45px（含 1px 边框），再被控件几何放大一轮得到 69px；
    这里用同一规则推导，100% 时退化为原值。
    """
    first = _scaled_metric(value, scale)
    if scale > 1.0:
        first += 1
    return max(1, int(round(first * float(scale))))


@dataclass(frozen=True)
class RowMetrics:
    """一组当前倍率下的完整行度量（预览与真实行同源）。"""

    scale: float
    row_container_height: int
    item_height: int
    min_row_height: int
    group_header_height: int
    controls_margin_left: int
    controls_margin_top: int
    controls_margin_right: int
    controls_margin_bottom: int
    controls_spacing: int
    header_margin_left_base: int
    header_margin_depth_step: int
    header_margin_top: int
    header_margin_right: int
    header_margin_bottom: int
    header_spacing: int
    header_toggle_size: int
    mark_size: int
    type_min_width: int
    small_button_width: int
    small_button_height: int
    small_button_reserve_width: int
    text_button_width: int
    text_button_height: int
    index_base_width: int
    index_padding: int
    index_label_height: int
    control_depth_step: int
    value_min_width: int
    note_value_ratio: float
    note_value_min_width: int
    note_min_width: int
    field_box_height: int
    note_box_height: int
    right_action_buttons: int


def _build_metrics(scale):
    s = max(0.375, min(5.4, float(scale)))
    if s == 1.0:
        return RowMetrics(
            scale=1.0,
            row_container_height=BASE_ROW_HEIGHT,
            item_height=BASE_ROW_HEIGHT,
            min_row_height=MIN_ROW_HEIGHT,
            group_header_height=GROUP_HEADER_HEIGHT,
            controls_margin_left=CONTROLS_MARGIN_LEFT,
            controls_margin_top=CONTROLS_MARGIN_TOP,
            controls_margin_right=CONTROLS_MARGIN_RIGHT,
            controls_margin_bottom=CONTROLS_MARGIN_BOTTOM,
            controls_spacing=CONTROLS_SPACING,
            header_margin_left_base=HEADER_MARGIN_LEFT_BASE,
            header_margin_depth_step=HEADER_MARGIN_DEPTH_STEP,
            header_margin_top=HEADER_MARGIN_TOP,
            header_margin_right=HEADER_MARGIN_RIGHT,
            header_margin_bottom=HEADER_MARGIN_BOTTOM,
            header_spacing=HEADER_SPACING,
            header_toggle_size=HEADER_TOGGLE_SIZE,
            mark_size=MARK_SIZE,
            type_min_width=TYPE_MIN_WIDTH,
            small_button_width=ACTION_BUTTON_WIDTH,
            small_button_height=ACTION_BUTTON_WIDTH,
            small_button_reserve_width=ACTION_BUTTON_WIDTH,
            text_button_width=ACTION_BUTTON_WIDTH,
            text_button_height=ACTION_BUTTON_WIDTH,
            index_base_width=INDEX_BASE_WIDTH,
            index_padding=INDEX_PADDING,
            index_label_height=_INDEX_LABEL_BASE_HEIGHT,
            control_depth_step=CONTROL_DEPTH_STEP,
            value_min_width=VALUE_MIN_WIDTH,
            note_value_ratio=NOTE_VALUE_RATIO,
            note_value_min_width=NOTE_VALUE_MIN_WIDTH,
            note_min_width=NOTE_MIN_WIDTH,
            field_box_height=FIELD_BOX_HEIGHT,
            note_box_height=NOTE_BOX_HEIGHT,
            right_action_buttons=RIGHT_ACTION_BUTTONS,
        )

    field_height = _double_scaled_control(FIELD_BOX_HEIGHT, s)
    base_height = _scaled_metric(BASE_ROW_HEIGHT, s)
    # 行容器必须容得下真实控件布局（150% 实测 79 = 字段高 69 + 上下边距 10）；
    # 100% 时 42px 本身已够高，保持原行距不回归。
    container_height = max(
        base_height, field_height + CONTROLS_MARGIN_TOP + CONTROLS_MARGIN_BOTTOM
    )
    # 列表项在行容器之外还有 Qt 的上下内边距（100% 实测 4px，150% 实测 6px）；
    # 只在容器被控件撑高时叠加，100% 仍返回 42。
    item_padding = _scaled_metric(4, s)
    item_height = (
        base_height if container_height <= base_height
        else container_height + item_padding
    )
    return RowMetrics(
        scale=s,
        row_container_height=container_height,
        item_height=item_height,
        min_row_height=base_height,
        group_header_height=_scaled_metric(GROUP_HEADER_HEIGHT, s),
        # B C01 实测：真实行 QHBoxLayout 的边距/间距只按屏幕密度缩放
        # （offscreen 密度 1.0 时不放大），150% 仍是 8/5/7/5、6。预览若按
        # 应用倍率放大边距，列位与行尾按钮会整体左移 10–25px，故此处与真实
        # 布局同源使用未放大值。
        controls_margin_left=CONTROLS_MARGIN_LEFT,
        controls_margin_top=CONTROLS_MARGIN_TOP,
        controls_margin_right=CONTROLS_MARGIN_RIGHT,
        controls_margin_bottom=CONTROLS_MARGIN_BOTTOM,
        controls_spacing=CONTROLS_SPACING,
        header_margin_left_base=HEADER_MARGIN_LEFT_BASE,
        header_margin_depth_step=HEADER_MARGIN_DEPTH_STEP,
        header_margin_top=HEADER_MARGIN_TOP,
        header_margin_right=HEADER_MARGIN_RIGHT,
        header_margin_bottom=HEADER_MARGIN_BOTTOM,
        header_spacing=HEADER_SPACING,
        header_toggle_size=_scaled_metric(HEADER_TOGGLE_SIZE, s),
        mark_size=_scaled_metric(MARK_SIZE, s),
        type_min_width=_scaled_metric(TYPE_MIN_WIDTH, s),
        small_button_width=_scaled_metric(ACTION_BUTTON_WIDTH, s),
        # 删除/测试按钮只被 QSS 放大一轮（B23：150% 为 45×46）。
        small_button_height=_scaled_metric(ACTION_BUTTON_WIDTH, s) + (
            1 if s > 1.0 else 0
        ),
        # 小按钮的 minimumSizeHint（150% 为 49）会被真实 _sync_note_column_width
        # 计入可用宽度预算，虽然布局最终仍按 45px 绘制；预览按同一预算收缩
        # value，剩余宽度回到 note，才能与真实 value/note 宽度一致。
        small_button_reserve_width=_scaled_metric(_TEXT_BUTTON_BASE_WIDTH, s) + 1,
        # 文字/设置按钮的真实 sizeHint 比小按钮宽（B23：150% 为 74×69）。
        text_button_width=_double_scaled_control(_TEXT_BUTTON_BASE_WIDTH, s),
        text_button_height=_double_scaled_control(ACTION_BUTTON_WIDTH, s),
        index_base_width=_scaled_metric(INDEX_BASE_WIDTH, s),
        index_padding=_scaled_metric(INDEX_PADDING, s),
        # B C01 实测：真实 StepIndexLabel 随行高拉伸（150% 为 65），
        # 不是固定的 43；预览取“字段框高 - 4”，与 100% 的 26 同一规律。
        index_label_height=max(1, field_height - 4),
        control_depth_step=_scaled_metric(CONTROL_DEPTH_STEP, s),
        value_min_width=_scaled_metric(VALUE_MIN_WIDTH, s),
        note_value_ratio=NOTE_VALUE_RATIO,
        # 真实 _sync_note_column_width 的下限仍是 180（42% 行宽占主导），
        # 只有 note 最小宽随倍率放大到 108。
        note_value_min_width=NOTE_VALUE_MIN_WIDTH,
        note_min_width=_scaled_metric(NOTE_MIN_WIDTH, s),
        field_box_height=field_height,
        # 备注框与真实 note_display.minimumHeight 同源（B23：150% 为 46）。
        note_box_height=_scaled_metric(NOTE_BOX_HEIGHT, s) + (
            1 if s > 1.0 else 0
        ),
        right_action_buttons=RIGHT_ACTION_BUTTONS,
    )


def scaled_metrics(scale):
    """返回指定倍率的完整行度量；1.0 与模块常量逐项一致。"""
    return _build_metrics(scale)


_BASE_METRICS = _build_metrics(1.0)


def header_indent(depth, row_metrics=None):
    """分组头左侧缩进：depth 为 1-based，与 presentation.build_group_presentations 一致。"""
    m = row_metrics or _BASE_METRICS
    depth = max(1, min(3, int(depth)))
    return m.header_margin_left_base + (depth - 1) * m.header_margin_depth_step


def control_indent(depth, row_metrics=None):
    """正文控件行左侧缩进：depth 为 0-based，与 set_group_presentation 一致。"""
    m = row_metrics or _BASE_METRICS
    depth = max(0, min(3, int(depth)))
    return m.controls_margin_left + depth * m.control_depth_step


def index_width(metrics, maximum_index, row_metrics=None):
    """编号列宽：与 StepIndexLabel.sizeHint() 同款算法。

    metrics 为 QFontMetrics；maximum_index 用于按最大序号预留宽度。
    """
    m = row_metrics or _BASE_METRICS
    if not isinstance(metrics, QFontMetrics):
        metrics = QFontMetrics(metrics)
    text_width = metrics.horizontalAdvance(f"{max(1, int(maximum_index))}.")
    return max(m.index_base_width, text_width + m.index_padding)


def visible_mark_width(mark_count, row_metrics=None):
    """可见标记列总宽（每个 MARK_SIZE，列间 spacing）。"""
    m = row_metrics or _BASE_METRICS
    count = max(0, int(mark_count))
    if count == 0:
        return 0
    return count * m.mark_size + (count - 1) * m.controls_spacing


def action_button_size(key, row_metrics=None, width_overrides=None):
    """行尾按钮矩形尺寸。

    文字/设置按钮（file/template/pick/config/timeline）与大按钮一致；
    删除/测试保持小按钮。100% 时两者同为 30×30，与既有预览几何一致。
    ``width_overrides`` 用于按真实文字宽度派生的按钮（如“展开录制”）。
    """
    m = row_metrics or _BASE_METRICS
    override = (width_overrides or {}).get(str(key))
    if override is not None:
        # 实测尺寸以 (width, height) 传入；旧调用方仍可只给宽度。
        if isinstance(override, (tuple, list)):
            return int(override[0]), int(override[1])
        return int(override), m.text_button_height
    if m.scale == 1.0:
        return ACTION_BUTTON_WIDTH, ACTION_BUTTON_WIDTH
    if str(key) in _SMALL_BUTTON_KEYS:
        return m.small_button_width, m.small_button_height
    return m.text_button_width, m.text_button_height


def action_reserved_width(action_keys, row_metrics=None, width_overrides=None):
    """真实布局为小按钮按 minimumSizeHint 预留、但绘制未占用的宽度。"""
    m = row_metrics or _BASE_METRICS
    total = 0
    for key in action_keys or ():
        if str(key) not in _SMALL_BUTTON_KEYS:
            continue
        if (width_overrides or {}).get(str(key)) is not None:
            # 实测尺寸已包含真实布局预留，不再叠加公式补丁。
            continue
        drawn, _height = action_button_size(key, m, width_overrides)
        total += max(0, m.small_button_reserve_width - drawn)
    return total


def right_action_width(button_count=RIGHT_ACTION_BUTTONS, row_metrics=None,
                       action_keys=None, width_overrides=None):
    """右侧操作区列宽（按钮 + 列间 spacing）。"""
    m = row_metrics or _BASE_METRICS
    if action_keys is not None:
        widths = [
            action_button_size(key, m, width_overrides)[0]
            for key in action_keys
        ]
        count = len(widths)
        if count == 0:
            return 0
        return sum(widths) + (count - 1) * m.controls_spacing
    count = max(0, int(button_count))
    if count == 0:
        return 0
    return count * m.small_button_width + (count - 1) * m.controls_spacing


def content_columns(rect, *, depth, maximum_index, metrics,
                    mark_count=0, right_buttons=RIGHT_ACTION_BUTTONS,
                    value_min=None, row_metrics=None, action_keys=None,
                    width_overrides=None):
    """计算正文行各列矩形，返回 dict：index/marks/type/value/actions。

    DESIGN：与真实 QHBoxLayout 的列顺序、固定宽度、最小宽度和 spacing 同源；
    参数列取剩余空间，窄时守住 value_min，动作列守住 TYPE_MIN_WIDTH。
    """
    m = row_metrics or _BASE_METRICS
    if not isinstance(metrics, QFontMetrics):
        metrics = QFontMetrics(metrics)
    if value_min is None:
        value_min = m.value_min_width
    left = rect.left() + control_indent(depth, m)
    top = rect.top() + m.controls_margin_top
    if m.scale == 1.0:
        # 100% 保持 v1.1.33 预览的闭区间高度（原位编辑器与列矩形逐像素一致）。
        height = max(
            1,
            (rect.bottom() - m.controls_margin_bottom)
            - (rect.top() + m.controls_margin_top),
        )
    else:
        # 高倍率用矩形高度推导，让 85px 正文区正好容纳 69px 字段框。
        height = max(
            1,
            int(rect.height())
            - m.controls_margin_top
            - m.controls_margin_bottom,
        )
    spacing = m.controls_spacing

    idx_w = index_width(metrics, maximum_index, m)
    marks_w = visible_mark_width(mark_count, m)
    actions_w = right_action_width(
        right_buttons, m, action_keys=action_keys,
        width_overrides=width_overrides,
    )
    fixed = idx_w + marks_w + actions_w + 3 * spacing  # 4 段之间的 3 个间距
    if m.scale == 1.0:
        # 100% 沿用既有分配（多减 1 个 spacing），保持原位编辑器/命中不变。
        available = (
            rect.width()
            - (left - rect.left())
            - m.controls_margin_right
            - fixed
            - spacing
        )
    else:
        # B C01：真实行 4 段之间只有 3 个 spacing，多减 1 个会让 value 列
        # 与行尾按钮整体左移；高倍率按真实 QHBoxLayout 公式分配。
        available = (
            rect.width()
            - (left - rect.left())
            - m.controls_margin_right
            - fixed
        )
    available = max(0, available)

    type_w = m.type_min_width
    value_w = available - type_w
    if value_w < value_min:
        # 窄窗：先压缩动作列到其仍可读的最小（至少 TYPE_MIN_WIDTH 的一半），再压参数列
        type_min = max(60, m.type_min_width // 2)
        shrink = min(m.type_min_width - type_min, value_min - value_w)
        type_w -= max(0, shrink)
        value_w = max(0, available - type_w)

    x = left
    columns = {}
    columns["index"] = QRect(x, top, idx_w, height)
    x += idx_w + spacing
    if marks_w:
        columns["marks"] = QRect(x, top, marks_w, height)
        x += marks_w + spacing
    else:
        columns["marks"] = QRect(x, top, 0, height)
    columns["type"] = QRect(x, top, type_w, height)
    x += type_w + spacing
    columns["value"] = QRect(x, top, value_w, height)
    x += value_w + spacing
    columns["actions"] = QRect(x, top, actions_w, height)
    return columns


def value_note_split(row_width, region_width, *, show_note, note_min_width,
                     ratio=None, min_value=None, apply_cap):
    """value / note 宽度的唯一数学实现（REVIEW-20261205-002）。

    真实行与轻量预览共用本函数：

    - ``row_width``：42% 基准宽度。真实行为 ``controls_widget.width()``；
      预览为正文区宽（与真实行同源）。
    - ``region_width``：扣除边距、其它控件与列间距后的 value+note 可用区。
      真实行传入 ``_available_value_width() + note_min_width``；预览传入
      ``value_rect.width() - controls_spacing``，两侧数值等价。
    - ``apply_cap``：与真实行同条件 ``note_min_width > NOTE_MIN_WIDTH``；
      100% 时 note 最小宽为 72，不进入上限分支，保持既有 180 下限行为。
    """
    ratio = NOTE_VALUE_RATIO if ratio is None else ratio
    min_value = NOTE_VALUE_MIN_WIDTH if min_value is None else min_value
    region_width = max(0, int(region_width))
    if not show_note:
        return region_width, 0
    pinned = max(int(min_value), int(int(row_width) * float(ratio)))
    if apply_cap:
        pinned = min(pinned, max(0, region_width - int(note_min_width)))
    pinned = max(0, pinned)
    return pinned, max(0, region_width - pinned)


def note_value_split(body_rect, value_rect, *, show_note, row_metrics=None,
                     reserved_width=0):
    """QRect 适配器：预览委托的唯一入口，数学实现见 ``value_note_split``。

    ``reserved_width`` 是真实布局按 ``minimumSizeHint`` 预留、但绘制未占用的
    宽度（小按钮 45 绘制 / 49 预留）。实测几何直接给出该差值，不再使用公式补丁。
    """
    m = row_metrics or _BASE_METRICS
    if not show_note:
        return value_rect, QRect(value_rect.left(), value_rect.top(), 0,
                                 value_rect.height())
    region_width = max(
        0, value_rect.width() - m.controls_spacing - max(0, int(reserved_width))
    )
    value_width, _note_width = value_note_split(
        max(0, body_rect.width()),
        region_width,
        show_note=True,
        note_min_width=m.note_min_width,
        ratio=m.note_value_ratio,
        min_value=m.note_value_min_width,
        apply_cap=m.note_min_width > NOTE_MIN_WIDTH,
    )
    value = QRect(value_rect.left(), value_rect.top(), value_width,
                  value_rect.height())
    note_x = value.right() + m.controls_spacing
    note = QRect(note_x, value_rect.top(),
                 max(0, value_rect.right() - note_x), value_rect.height())
    return value, note


def action_button_rects(actions_rect, labels, row_metrics=None,
                        width_overrides=None):
    """Right-aligned hit rectangles shared by lightweight drawing and editorEvent.

    REVIEW-20261205-001：150% 下文字/设置按钮（74×69）与删除/测试小按钮
    （45×46）尺寸不同，按 key 分组排布并垂直居中；100% 保持原 30px 等宽矩形。
    ``width_overrides`` 用于“展开录制”等按真实文字宽度派生的按钮。
    """
    m = row_metrics or _BASE_METRICS
    count = max(0, len(labels))
    if count == 0 or not actions_rect.isValid():
        return []
    if m.scale == 1.0:
        # 100% 保持 v1.1.40 原矩形（等宽 30、占满单元格高度）；实测覆盖
        # （timeline 例外）按真实宽度排布，其余仍为 30。
        overrides = width_overrides or {}
        widths = []
        for index in range(count):
            override = overrides.get(labels[index][0])
            if isinstance(override, (tuple, list)):
                widths.append(int(override[0]))
            elif override is not None:
                widths.append(int(override))
            else:
                widths.append(ACTION_BUTTON_WIDTH)
        total = sum(widths) + (count - 1) * m.controls_spacing
        x = max(actions_rect.left(), actions_rect.right() - total + 1)
        y = actions_rect.top()
        height = max(1, actions_rect.height())
        rectangles = []
        for index in range(count):
            width = widths[index]
            rect = QRect(x, y, width, height)
            rectangles.append((labels[index][0], rect))
            x += width + m.controls_spacing
        return rectangles
    widths = [
        action_button_size(label[0], m, width_overrides)[0]
        for label in labels
    ]
    total = sum(widths) + (count - 1) * m.controls_spacing
    x = max(actions_rect.left(), actions_rect.right() - total + 1)
    cell_top = actions_rect.top()
    cell_height = max(1, actions_rect.height())
    rectangles = []
    for index in range(count):
        key = labels[index][0]
        width, target_height = action_button_size(key, m, width_overrides)
        height = min(target_height, cell_height)
        y = cell_top + (cell_height - height) // 2
        rect = QRect(x, y, width, height)
        rectangles.append((key, rect))
        x += width + m.controls_spacing
    return rectangles


def header_layout(rect, depth, title_width=0, count_width=0, row_metrics=None):
    """分组头内部矩形：toggle / title / count，与真实 QFrame 同序。"""
    m = row_metrics or _BASE_METRICS
    depth = max(1, min(3, int(depth)))
    left = rect.left() + header_indent(depth, m)
    top = rect.top() + m.header_margin_top
    bottom = rect.bottom() - m.header_margin_bottom
    height = max(1, bottom - top)
    toggle = QRect(left, top, m.header_toggle_size, m.header_toggle_size)
    title_x = left + m.header_toggle_size + m.header_spacing
    title = QRect(title_x, top, max(0, title_width), height)
    count_x = rect.right() - m.header_margin_right - max(0, count_width)
    count = QRect(count_x, top, max(0, count_width), height)
    return {"toggle": toggle, "title": title, "count": count}


def elide(metrics, text, width):
    """按列宽截断文本；宽度不足时返回空串，避免溢出相邻列。"""
    if width <= 0 or not text:
        return ""
    if not isinstance(metrics, QFontMetrics):
        metrics = QFontMetrics(metrics)
    return metrics.elidedText(str(text), Qt.ElideRight, int(width))
