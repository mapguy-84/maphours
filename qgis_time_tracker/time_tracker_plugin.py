"""
TimeTrackerPlugin – QGIS 4 / Qt 6 entry point.

Qt 6 migration notes
--------------------
* QEvent.Type enum members are accessed as QEvent.Type.MouseMove etc. in
  PyQt6, but PyQt5 exposes them as QEvent.MouseMove.  To support BOTH
  Qt5 (QGIS 3.x) and Qt6 (QGIS 4.x) we resolve enum values at import time
  via _ev() so the same code runs on either stack.
* All other APIs used here (QObject, QApplication, QgsProject) are
  identical between Qt5 and Qt6.

Lifecycle
---------
initGui()  → create DB, tracker, toolbar widget; install event filters;
             connect project signals; call load_project().
unload()   → stop tracker (flush to DB), remove filters, disconnect signals,
             remove toolbar, close DB connection.

Project signals
---------------
readProject  – fires after a .qgs/.qgz has been read.
projectSaved – fires during Save/Save-As; for .qgz it precedes the final file, so
               the change is applied only once the file exists on disk.
cleared      – fires when the user opens a new empty project.
"""

import os

from qgis.core import Qgis, QgsApplication, QgsMessageLog, QgsProject
from qgis.PyQt.QtCore import QEvent, QObject, QTimer
from qgis.PyQt.QtWidgets import QApplication

from .core.persistence import PersistenceManager
from .core.i18n import tr
from .core.project_keys import is_storage_uri, normalize_project_path
from .core.settings import TrackerSettings
from .core.tracker import (
    TimeTracker,
    TrackerState,
    current_project_name,
    current_project_path,
)
from .ui.toolbar_widget import TrackerWidget

_LOG_TAG = "QGIS Time Tracker"

# ── Qt5 / Qt6 event-type compat ───────────────────────────────────────────────


def _ev(*names):
    """
    Resolve QEvent enum members for both PyQt5 (QEvent.MouseMove) and
    PyQt6 (QEvent.Type.MouseMove).  Falls back gracefully if a name is
    unavailable on the current Qt version.
    """
    results = set()
    for name in names:
        # PyQt6 style
        t = getattr(getattr(QEvent, "Type", None), name, None)
        if t is not None:
            results.add(t)
            continue
        # PyQt5 style
        t = getattr(QEvent, name, None)
        if t is not None:
            results.add(t)
    return frozenset(results)


def _project_exists(path: str) -> bool:
    if not is_storage_uri(path):
        return os.path.isfile(path)
    storage = QgsApplication.projectStorageRegistry().projectStorageFromUri(path)
    return bool(storage and storage.readProjectStorageMetadata(path)[0])


# ── event filters ─────────────────────────────────────────────────────────────


class _ActivityFilter(QObject):
    """
    Installed on QApplication to detect user activity.
    Forwards any mouse/keyboard event to tracker.record_activity()
    so the idle timer is reset correctly.  Never consumes events.
    """

    _WATCHED = _ev("MouseMove", "MouseButtonPress", "KeyPress", "Wheel", "TabletMove")

    def __init__(self, tracker, parent=None):
        super().__init__(parent)
        self._t = tracker

    def eventFilter(self, obj, event):
        if event.type() in self._WATCHED:
            self._t.record_activity()
        return False


class _WindowFilter(QObject):
    """
    Installed on QApplication.
    Triggers auto-pause only when the QGIS application loses focus
    (only if the user has enabled pause_on_focus_loss in settings).
    """

    _DEACTIVATE = _ev("ApplicationDeactivate")

    def __init__(self, tracker, settings, parent=None):
        super().__init__(parent)
        self._t = tracker
        self._cfg = settings

    def eventFilter(self, obj, event):
        # Check the event type first: reading settings for every event is costly.
        if event.type() in self._DEACTIVATE and self._cfg.pause_on_focus_loss:
            if self._t.state == TrackerState.RUNNING:
                self._t.pause(reason="focus")
        return False


# ── plugin ────────────────────────────────────────────────────────────────────


class TimeTrackerPlugin:

    def __init__(self, iface):
        self._iface = iface
        self._toolbar = None
        self._widget = None
        self._tracker = None
        self._db = None
        self._cfg = None
        self._act_filter = None
        self._win_filter = None
        self._pending_save = None

    # ── QGIS lifecycle ────────────────────────────────────────────────────────

    def initGui(self):
        self._cfg = TrackerSettings()
        self._db = PersistenceManager()  # crash-recovery runs here
        self._report_recovery_errors()
        self._tracker = TimeTracker(self._db, self._cfg)

        # toolbar
        self._toolbar = self._iface.addToolBar(tr("Time Tracker", self._cfg.language))
        self._toolbar.setObjectName("TimeTrackerToolBar")
        self._widget = TrackerWidget(self._tracker, self._db, self._cfg)
        self._toolbar.addWidget(self._widget)
        self._tracker.settings_changed.connect(self._retranslate_toolbar)

        # event filters
        app = QApplication.instance()
        if app is None:
            raise RuntimeError("The QGIS Qt application is not available.")
        self._act_filter = _ActivityFilter(self._tracker)
        app.installEventFilter(self._act_filter)

        self._win_filter = _WindowFilter(self._tracker, self._cfg)
        app.installEventFilter(self._win_filter)

        # project signals
        proj = QgsProject.instance()
        proj.readProject.connect(self._on_read)
        proj.projectSaved.connect(self._on_saved)
        proj.cleared.connect(self._on_cleared)

        # load whatever project is already open (if plugin is activated mid-session)
        self._tracker.load_project()

    def _report_recovery_errors(self):
        errors = self._db.consume_recovery_errors()
        if not errors:
            return
        latest = errors[-1]
        message = (
            tr(
                "{count} session(s) could not be recovered and were preserved for "
                "diagnosis. See the QGIS message log.",
                self._cfg.language,
                count=len(errors),
            )
        )
        QgsMessageLog.logMessage(
            f"{message} "
            + tr(
                "Last project: {project}\nError: {error}",
                self._cfg.language,
                project=latest["project_path"],
                error=latest["error_message"],
            ),
            _LOG_TAG,
            Qgis.MessageLevel.Warning,
        )
        try:
            self._iface.messageBar().pushWarning(
                tr("Time Tracker", self._cfg.language), message
            )
        except (AttributeError, RuntimeError):
            QgsMessageLog.logMessage(
                "The message bar was not available to display the warning.",
                _LOG_TAG,
                Qgis.MessageLevel.Info,
            )

    def unload(self):
        if self._tracker:
            self._finish_save()
            self._tracker.stop()

        app = QApplication.instance()
        if self._act_filter:
            if app is not None:
                app.removeEventFilter(self._act_filter)
            self._act_filter = None

        if self._win_filter:
            if app is not None:
                app.removeEventFilter(self._win_filter)
            self._win_filter = None

        proj = QgsProject.instance()
        for sig, slot in [
            (proj.readProject, self._on_read),
            (proj.projectSaved, self._on_saved),
            (proj.cleared, self._on_cleared),
        ]:
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                # O sinal pode já ter sido destruído durante o encerramento do QGIS.
                continue

        if self._toolbar:
            self._iface.mainWindow().removeToolBar(self._toolbar)
            if self._widget is not None:
                self._widget.deleteLater()
                self._widget = None
            self._toolbar.deleteLater()
            self._toolbar = None

        if self._db:
            self._db.close()
            self._db = None
        self._tracker = None

    def _retranslate_toolbar(self):
        if self._toolbar is not None:
            self._toolbar.setWindowTitle(tr("Time Tracker", self._cfg.language))

    def open_tool(self):
        """Show and focus the Time Tracker toolbar."""
        if self._toolbar is None:
            raise RuntimeError("The Time Tracker toolbar has not been initialized.")
        self._toolbar.show()
        self._toolbar.raise_()
        if self._widget is not None:
            self._widget.show()
            self._widget.setFocus()

    # ── project signal handlers ───────────────────────────────────────────────

    def _on_read(self, doc=None):
        self._finish_save()
        self._tracker.load_project()

    def _on_saved(self):
        """
        Remember the saved path and apply it when control returns to Qt.
        Reading or clearing a project first also applies it, so saving and
        immediately opening another project does not lose the change.
        """
        new_key = current_project_path()
        if (
            not new_key
            or normalize_project_path(new_key) == self._tracker.project_key
        ):
            return
        self._pending_save = (new_key, current_project_name())
        QTimer.singleShot(0, self._finish_save)

    def _finish_save(self):
        pending, self._pending_save = self._pending_save, None
        if pending is None or self._tracker is None:
            return
        path, name = pending
        if _project_exists(path):
            self._tracker.on_project_saved(path, name)

    def _on_cleared(self):
        self._finish_save()
        if self._tracker.state != TrackerState.STOPPED:
            self._tracker.stop()
        self._tracker.load_project(force_new_unsaved=True, allow_auto_start=False)
        # QGIS also emits cleared() right before reading a project. Defer the
        # start so opening a file does not record a spurious unsaved session.
        key = self._tracker.project_key
        QTimer.singleShot(0, lambda: self._auto_start_cleared_project(key))

    def _auto_start_cleared_project(self, key):
        if (
            self._tracker is not None
            and self._tracker.project_key == key
            and self._tracker.state == TrackerState.STOPPED
            and self._cfg.auto_start_on_open
        ):
            self._tracker.start()
