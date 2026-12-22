"""Report tab: tracked time by period, project and day."""

import os
from datetime import date, timedelta

from qgis.PyQt.QtCore import QDate
from qgis.PyQt.QtWidgets import (
    QComboBox,
    QDateEdit,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.i18n import tr
from ..core.report import format_hms, group_rows, write_report_csv
from .table_helpers import (
    SortItem,
    align_center,
    no_edit,
    resize_contents,
    select_rows,
    stretch,
)


def period_dates(period: str, today: date):
    """First and last day of a preset period."""
    month_start = today.replace(day=1)
    if period == "week":
        return today - timedelta(days=today.weekday()), today
    if period == "last_month":
        last_day = month_start - timedelta(days=1)
        return last_day.replace(day=1), last_day
    if period == "year":
        return today.replace(month=1, day=1), today
    return month_start, today


class ReportTab(QWidget):
    def __init__(self, persistence, tracker=None, language="en", parent=None):
        super().__init__(parent)
        self._db = persistence
        self._tracker = tracker
        self._language = language
        self._groups = []
        self._build_ui()
        self._apply_period()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()

        self._period = QComboBox()
        for label, value in (
            ("This month", "month"),
            ("This week", "week"),
            ("Last month", "last_month"),
            ("This year", "year"),
            ("Custom", "custom"),
        ):
            self._period.addItem(self._t(label), value)
        filters.addWidget(QLabel(self._t("Period:")))
        filters.addWidget(self._period)

        self._start = QDateEdit()
        self._end = QDateEdit()
        for label, editor in (("From:", self._start), ("To:", self._end)):
            editor.setCalendarPopup(True)
            editor.setDisplayFormat(
                "dd/MM/yyyy" if self._language == "pt" else "yyyy-MM-dd"
            )
            # Some Windows styles underestimate the room taken by the drop-down arrow.
            editor.setMinimumWidth(editor.sizeHint().width() + 24)
            filters.addWidget(QLabel(self._t(label)))
            filters.addWidget(editor)
        filters.addStretch()
        layout.addLayout(filters)

        options = QHBoxLayout()

        self._project = QComboBox()
        self._project.setMinimumContentsLength(18)
        options.addWidget(QLabel(self._t("Project") + ":"))
        options.addWidget(self._project, 1)

        self._grouping = QComboBox()
        for label, value in (
            ("By project", "project"),
            ("By day", "day"),
            ("By day and project", "day_project"),
        ):
            self._grouping.addItem(self._t(label), value)
        options.addWidget(QLabel(self._t("Group:")))
        options.addWidget(self._grouping)
        layout.addLayout(options)

        self._table = QTableWidget(0, 4)
        self._table.setHorizontalHeaderLabels(
            [self._t("Date"), self._t("Project"), self._t("Duration"), self._t("Hours")]
        )
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, resize_contents())
        header.setSectionResizeMode(1, stretch())
        header.setSectionResizeMode(2, resize_contents())
        header.setSectionResizeMode(3, resize_contents())
        self._table.setEditTriggers(no_edit())
        self._table.setSelectionBehavior(select_rows())
        self._table.setAlternatingRowColors(True)
        self._table.verticalHeader().setVisible(False)
        layout.addWidget(self._table)

        bottom = QHBoxLayout()
        self._total = QLabel()
        self._total.setStyleSheet("font-weight:700;")
        bottom.addWidget(self._total)
        bottom.addStretch()
        self._export = QPushButton(self._t("Export report"))
        self._export.clicked.connect(self._export_csv)
        bottom.addWidget(self._export)
        layout.addLayout(bottom)

        self._period.currentIndexChanged.connect(self._apply_period)
        self._start.dateChanged.connect(self._on_date_edited)
        self._end.dateChanged.connect(self._on_date_edited)
        self._project.currentIndexChanged.connect(self._reload_table)
        self._grouping.currentIndexChanged.connect(self._reload_table)

    def reload(self):
        """Refresh the project list and the table, keeping the current filters."""
        selected = self._project.currentData()
        self._project.blockSignals(True)
        self._project.clear()
        self._project.addItem(self._t("All projects"), "")
        for row in self._db.get_all_projects():
            self._project.addItem(
                self._display_name(row["project_name"]), row["project_path"]
            )
            self._project.setItemData(
                self._project.count() - 1, row["project_path"], _tooltip_role()
            )
        index = self._project.findData(selected) if selected else 0
        self._project.setCurrentIndex(max(0, index))
        self._project.blockSignals(False)
        self._reload_table()

    def _apply_period(self, *_):
        period = self._period.currentData()
        if period != "custom":
            for editor, value in zip(
                (self._start, self._end), period_dates(period, date.today())
            ):
                editor.blockSignals(True)
                editor.setDate(QDate(value.year, value.month, value.day))
                editor.blockSignals(False)
        self.reload()

    def _on_date_edited(self, *_):
        self._period.blockSignals(True)
        self._period.setCurrentIndex(self._period.findData("custom"))
        self._period.blockSignals(False)
        self._reload_table()

    def _selected_range(self):
        dates = [
            date(value.year(), value.month(), value.day())
            for value in (self._start.date(), self._end.date())
        ]
        return min(dates), max(dates)

    def _collect_rows(self):
        start, end = (value.isoformat() for value in self._selected_range())
        rows = self._db.get_period_rows(start, end)
        if self._tracker is not None:
            rows += [
                row
                for row in self._tracker.live_period_rows()
                if start <= row["date"] <= end
            ]
        project = self._project.currentData()
        if project:
            rows = [row for row in rows if row["project_path"] == project]
        return rows

    def _reload_table(self, *_):
        grouping = self._grouping.currentData()
        self._groups = group_rows(self._collect_rows(), grouping)
        self._table.setSortingEnabled(False)
        self._table.setRowCount(len(self._groups))
        for index, group in enumerate(self._groups):
            seconds = group["seconds"]
            self._table.setItem(
                index, 0, SortItem(self._display_date(group["date"]), group["date"])
            )
            project_item = QTableWidgetItem(self._display_name(group["project_name"]))
            project_item.setToolTip(group["project_path"])
            self._table.setItem(index, 1, project_item)
            for column, text in ((2, format_hms(seconds)), (3, self._hours(seconds))):
                item = SortItem(text, seconds)
                item.setTextAlignment(align_center())
                self._table.setItem(index, column, item)
        self._table.setColumnHidden(0, grouping == "project")
        self._table.setColumnHidden(1, grouping == "day")

        total = sum(group["seconds"] for group in self._groups)
        self._total.setText(
            self._t(
                "Total in period: {total} ({hours} h)",
                total=format_hms(total),
                hours=self._hours(total),
            )
        )
        self._export.setEnabled(bool(self._groups))

    def _export_csv(self):
        start, end = self._selected_range()
        path, _ = QFileDialog.getSaveFileName(
            self,
            self._t("Export report"),
            os.path.expanduser(f"~/time_report_{start}_{end}.csv"),
            "CSV Files (*.csv)",
        )
        if not path:
            return
        try:
            write_report_csv(path, self._groups, self._grouping.currentData())
        except OSError as exc:
            QMessageBox.critical(self, self._t("Export error"), str(exc))
            return
        QMessageBox.information(
            self,
            self._t("Export report"),
            self._t("File saved to:\n{path}", path=path),
        )

    def _hours(self, seconds):
        text = f"{seconds / 3600:.2f}"
        return text.replace(".", ",") if self._language == "pt" else text

    def _display_date(self, value):
        if self._language == "pt" and value:
            return date.fromisoformat(value).strftime("%d/%m/%Y")
        return value

    def _display_name(self, name):
        if name in {"Unsaved project", "Projeto não salvo"}:
            return self._t("Unsaved project")
        return name

    def _t(self, text, **values):
        return tr(text, self._language, **values)


def _tooltip_role():
    from qgis.PyQt.QtCore import Qt

    return getattr(Qt, "ItemDataRole", Qt).ToolTipRole
