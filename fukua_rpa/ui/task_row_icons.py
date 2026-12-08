"""Shared step-row action icon sources.

FR-LAYOUT-20261204-002: the real ``TaskRow`` and the lightweight preview
delegate must draw the same gear / trash glyphs.  The SVG is loaded once per
process; callers cache the rendered pixmap for the painter hot path instead of
reloading it on every paint.
"""

import os
from functools import lru_cache

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QStyle

from ..paths import get_resource_path

_SETTINGS_SVG = os.path.join("assets", "step_settings.svg")


@lru_cache(maxsize=1)
def _settings_qicon():
    return QIcon(get_resource_path(_SETTINGS_SVG))


def settings_icon(style=None):
    """Gear icon shared by the real row and the lightweight delegate."""
    icon = _settings_qicon()
    if icon.isNull() and style is not None:
        icon = style.standardIcon(QStyle.SP_FileDialogDetailedView)
    return icon


def trash_icon(style):
    """Trash icon shared by the real row and the lightweight delegate."""
    return style.standardIcon(QStyle.SP_TrashIcon)


def action_icon(style, key):
    """Return the shared icon for ``key`` or None for text-only actions."""
    if key == "config":
        return settings_icon(style)
    if key == "delete":
        return trash_icon(style)
    return None
