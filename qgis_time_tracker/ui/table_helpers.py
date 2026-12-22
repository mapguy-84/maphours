"""Shared table items and Qt5/Qt6 enum helpers."""

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QTableWidget,
    QTableWidgetItem,
)

# ── Qt5 / Qt6 enum compat ──────────────────────────────────────────────────────


def qt_enum(root, *chain, fallback=None):
    obj = root
    for attr in chain:
        obj = getattr(obj, attr, None)
        if obj is None:
            return fallback
    return obj if obj is not None else fallback


def user_role():
    return qt_enum(Qt, "ItemDataRole", "UserRole") or qt_enum(Qt, "UserRole")


def align_center():
    return qt_enum(Qt, "AlignmentFlag", "AlignCenter") or qt_enum(Qt, "AlignCenter")


def descending():
    return qt_enum(Qt, "SortOrder", "DescendingOrder")


def no_edit():
    if hasattr(QAbstractItemView, "NoEditTriggers"):
        return QAbstractItemView.NoEditTriggers
    if hasattr(QAbstractItemView, "EditTrigger"):
        return QAbstractItemView.EditTrigger.NoEditTriggers
    raise AttributeError("Could not resolve NoEditTriggers")


def select_rows():
    return qt_enum(QAbstractItemView, "SelectionBehavior", "SelectRows") or qt_enum(
        QTableWidget, "SelectRows"
    )


def single_selection():
    return qt_enum(QAbstractItemView, "SelectionMode", "SingleSelection") or qt_enum(
        QTableWidget, "SingleSelection"
    )


def resize_contents():
    return qt_enum(QHeaderView, "ResizeMode", "ResizeToContents") or qt_enum(
        QHeaderView, "ResizeToContents"
    )


def stretch():
    return qt_enum(QHeaderView, "ResizeMode", "Stretch") or qt_enum(QHeaderView, "Stretch")


class SortItem(QTableWidgetItem):
    def __init__(self, text, sort_value):
        super().__init__(text)
        self._sort_value = sort_value

    def __lt__(self, other):
        if isinstance(other, SortItem):
            return self._sort_value < other._sort_value
        return super().__lt__(other)
