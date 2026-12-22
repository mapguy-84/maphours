import sqlite3
import time as time_module
from datetime import date, datetime, time, timedelta, timezone

import pytest

from maphours.core.persistence import PersistenceManager
from maphours.core.persistence import _split_daily_seconds
from maphours.core.project_keys import normalize_project_path
from maphours.core.tracker import TimeTracker, TrackerState


def _record_session(database, project_path, seconds):
    started_at = database.begin_active_session(project_path, 0)
    database.end_active_session(project_path, started_at, seconds)


def test_persistence_records_session_daily_total_and_exports(tmp_path):
    database = PersistenceManager(str(tmp_path / "profile"))
    _record_session(database, "/projects/harvest.qgz", 125)

    assert database.get_project_seconds("/projects/harvest.qgz") == 125
    assert database.get_today_seconds() == 125
    assert database.get_sessions("/projects/harvest.qgz")[0]["duration_seconds"] == 125

    csv_path = tmp_path / "time.csv"
    json_path = tmp_path / "time.json"
    database.export_csv(str(csv_path))
    database.export_json(str(json_path))

    assert "total_time_hms" in csv_path.read_text(encoding="utf-8")
    assert '"duration_seconds": 125' in json_path.read_text(encoding="utf-8")
    database.close()


def test_project_path_migration_merges_existing_daily_totals(tmp_path):
    database = PersistenceManager(str(tmp_path / "profile"))
    old_path = "__unsaved__"
    saved_path = "/projects/harvest.qgz"
    _record_session(database, old_path, 40)
    _record_session(database, saved_path, 20)

    database.migrate_project_path(old_path, saved_path, "Harvest")

    assert database.get_project_seconds(saved_path) == 60
    assert len(database.get_sessions(saved_path)) == 2
    assert database.get_today_seconds() == 60
    assert database.get_project_seconds(old_path) == 0
    assert all(p["project_path"] != old_path for p in database.get_all_projects())
    database.close()


def test_daily_seconds_are_split_at_local_midnight():
    local_tz = datetime.now().astimezone().tzinfo
    start = datetime.combine(date.today(), time(23, 59, 30), tzinfo=local_tz)

    buckets = _split_daily_seconds(start.isoformat(), 90)

    assert buckets == [
        (date.today().isoformat(), 30),
        ((date.today() + timedelta(days=1)).isoformat(), 60),
    ]


def test_reset_preserves_history_without_recounting_old_sessions(tmp_path):
    database = PersistenceManager(str(tmp_path / "profile"))
    project = "/projects/harvest.qgz"
    _record_session(database, project, 120)
    database.reset_project_seconds(project)

    started_at = database.begin_active_session(project, 0)
    database.end_active_session(project, started_at, 30)
    new_session = next(
        row for row in database.get_sessions(project) if row["duration_seconds"] == 30
    )
    database.delete_session(new_session["id"])

    assert database.get_project_seconds(project) == 0
    old_session = database.get_sessions(project)[0]
    assert old_session["duration_seconds"] == 120
    assert old_session["counts_toward_total"] == 0
    database.close()


def test_current_week_ignores_previous_week_bucket(tmp_path):
    database = PersistenceManager(str(tmp_path / "profile"))
    project = "/projects/harvest.qgz"
    database._ensure_project(project, "Harvest")
    project_id = database._project_id(project)
    today = date.today()
    previous_sunday = today - timedelta(days=today.weekday() + 1)
    database._conn.executemany(
        "INSERT INTO daily_totals(work_date, project_id, day_seconds) VALUES (?,?,?)",
        [
            (previous_sunday.isoformat(), project_id, 3600),
            (today.isoformat(), project_id, 7200),
        ],
    )
    database._conn.commit()

    assert database.get_current_week_seconds() == 7200
    assert database.get_weekly_totals(weeks=1) == [
        {
            "week_start": (
                today - timedelta(days=today.weekday())
            ).isoformat(),
            "total_seconds": 7200,
        }
    ]
    database.close()


def test_invalid_crash_record_is_quarantined_for_diagnosis(tmp_path):
    profile = str(tmp_path / "profile")
    database = PersistenceManager(profile)
    database._conn.execute(
        "INSERT INTO active_session "
        "(id, project_path, start_time, last_heartbeat, base_seconds) "
        "VALUES (1, ?, ?, ?, 0)",
        ("/projects/harvest.qgz", "invalid", "invalid"),
    )
    database._conn.commit()
    database.close()

    recovered = PersistenceManager(profile)
    active = recovered._conn.execute("SELECT id FROM active_session").fetchone()
    errors = recovered.get_recovery_errors()

    assert active is None
    assert errors[0]["project_path"] == "/projects/harvest.qgz"
    assert "ValueError" in errors[0]["error_message"]
    assert len(recovered.consume_recovery_errors()) == 1
    assert recovered.consume_recovery_errors() == []
    recovered.close()


def test_crash_recovery_discards_session_below_minimum(tmp_path):
    profile = str(tmp_path / "profile")
    database = PersistenceManager(profile)
    started = datetime(2026, 7, 23, 12, 0, tzinfo=timezone.utc)
    heartbeat = started + timedelta(seconds=10)
    database._conn.execute(
        "INSERT INTO active_session "
        "(id, project_path, start_time, last_heartbeat, base_seconds, "
        "min_session_seconds) VALUES (1, ?, ?, ?, 0, 60)",
        (
            "/projects/harvest.qgz",
            started.isoformat(),
            heartbeat.isoformat(),
        ),
    )
    database._conn.commit()
    database.close()

    recovered = PersistenceManager(profile)

    assert recovered.get_sessions("/projects/harvest.qgz") == []
    assert (
        recovered._conn.execute("SELECT id FROM active_session").fetchone() is None
    )
    recovered.close()


def test_schema_migration_reconciles_legacy_reset_history(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    connection = sqlite3.connect(profile / "maphours.db")
    connection.executescript(
        """
        CREATE TABLE schema_version (version INTEGER NOT NULL);
        INSERT INTO schema_version VALUES (2);
        CREATE TABLE projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_path TEXT UNIQUE NOT NULL,
            project_name TEXT NOT NULL DEFAULT '',
            total_seconds INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            last_accessed TEXT NOT NULL
        );
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            start_time TEXT NOT NULL,
            end_time TEXT,
            duration_seconds INTEGER NOT NULL DEFAULT 0,
            recovered INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE active_session (
            id INTEGER PRIMARY KEY,
            project_path TEXT NOT NULL,
            start_time TEXT NOT NULL,
            last_heartbeat TEXT NOT NULL,
            base_seconds INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE daily_totals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            work_date TEXT NOT NULL,
            project_id INTEGER NOT NULL,
            day_seconds INTEGER NOT NULL DEFAULT 0,
            UNIQUE (work_date, project_id)
        );
        INSERT INTO projects
            (project_path, project_name, total_seconds, created_at, last_accessed)
            VALUES ('/projects/harvest.qgz', 'Harvest', 30, '2026-07-01', '2026-07-23');
        INSERT INTO sessions
            (project_id, start_time, end_time, duration_seconds, recovered)
            VALUES
            (1, '2026-07-01T10:00:00+00:00', '2026-07-01T10:02:00+00:00', 120, 0),
            (1, '2026-07-23T10:00:00+00:00', '2026-07-23T10:00:30+00:00', 30, 0);
        """
    )
    connection.commit()
    connection.close()

    database = PersistenceManager(str(profile))
    sessions = database.get_sessions("/projects/harvest.qgz")

    assert database._conn.execute("SELECT version FROM schema_version").fetchone()[
        "version"
    ] == 8
    backup_path = profile / "maphours.db.bak-v2"
    assert backup_path.is_file()
    backup = sqlite3.connect(backup_path)
    assert backup.execute("SELECT version FROM schema_version").fetchone()[0] == 2
    assert (
        backup.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='recovery_errors'"
        ).fetchone()
        is None
    )
    backup.close()
    assert [row["counts_toward_total"] for row in sessions] == [1, 0]
    database.delete_session(sessions[0]["id"])
    assert database.get_project_seconds("/projects/harvest.qgz") == 0
    database.close()


def test_equivalent_project_paths_share_the_same_record(tmp_path):
    database = PersistenceManager(str(tmp_path / "profile"))
    canonical = str(tmp_path / "projects" / "harvest.qgz")
    equivalent = str(tmp_path / "projects" / "subfolder" / ".." / "harvest.qgz")

    _record_session(database, equivalent, 25)

    assert normalize_project_path(equivalent) == normalize_project_path(canonical)
    assert database.get_project_seconds(canonical) == 25
    assert len(database.get_all_projects()) == 1
    database.close()


def test_windows_project_paths_are_case_and_separator_insensitive():
    first = normalize_project_path(r"C:\Projects\Harvest\map.qgz")
    second = normalize_project_path(r"c:/projects/harvest/.\map.qgz")

    assert first == second


def test_path_migration_merges_preexisting_equivalent_records(tmp_path):
    profile = tmp_path / "profile"
    database = PersistenceManager(str(profile))
    now = "2026-07-23T12:00:00+00:00"
    database._conn.executemany(
        "INSERT INTO projects "
        "(project_path, project_name, total_seconds, created_at, last_accessed) "
        "VALUES (?,?,?,?,?)",
        [
            ("/projects/harvest.qgz", "Harvest", 20, now, now),
            ("/projects/sub/../harvest.qgz", "Duplicate harvest", 10, now, now),
        ],
    )
    database._conn.execute("UPDATE schema_version SET version=5")
    database._conn.commit()
    database.close()

    migrated = PersistenceManager(str(profile))

    assert len(migrated.get_all_projects()) == 1
    assert migrated.get_project_seconds("/projects/harvest.qgz") == 30
    migrated.close()


class _TrackerDatabase:
    def __init__(self):
        self.updated = []
        self.completed = []
        self.started = 0
        self.total = 0
        self.active_cleared = False
        self.migrations = []

    def begin_active_session(
        self, project_path, min_session_seconds=0
    ):
        assert project_path == "/projects/harvest.qgz"
        self.started += 1
        return "2026-07-23T12:00:00+00:00"

    def end_active_session(
        self, project_path, started_at, seconds, project_name
    ):
        self.total += seconds
        self.updated.append((project_path, self.total, project_name))
        self.completed.append((project_path, started_at, seconds))
        return self.total

    def clear_active_session(self):
        self.active_cleared = True

    def get_today_seconds(self):
        return 0

    def get_project_seconds(self, _project_path):
        return 0

    def migrate_project_path(self, old_path, new_path, new_name):
        self.migrations.append((old_path, new_path, new_name))


class _TrackerConfiguration:
    idle_timeout_minutes = 0
    auto_start_on_open = False
    auto_resume_after_idle = False
    min_session_seconds = 0
    pause_on_focus_loss = False
    show_project_name = False
    show_daily_progress = False
    daily_goal_hours = 0
    notify_on_session_end = False
    confirm_on_reset = True
    language = "en"


def test_tracker_start_pause_resume_and_stop(qgis_application, monkeypatch):
    from maphours.core import tracker as tracker_module

    database = _TrackerDatabase()
    tracker = TimeTracker(database, _TrackerConfiguration())
    tracker._project_key = "/projects/harvest.qgz"
    tracker._project_name = "Harvest"
    clock = iter((100.0, 105.0, 110.0, 115.0, 120.0))
    monkeypatch.setattr(tracker_module.time, "monotonic", lambda: next(clock))

    tracker.start()
    assert tracker.state == TrackerState.RUNNING
    assert tracker.current_seconds() == 5
    tracker.pause()
    assert tracker.state == TrackerState.PAUSED
    assert tracker.current_seconds() == 10

    tracker.start()
    tracker.stop()

    assert tracker.state == TrackerState.STOPPED
    assert database.started == 2
    assert database.updated[-1] == ("/projects/harvest.qgz", 15, "Harvest")
    assert database.completed[-1][-1] == 5


def test_tracker_discards_session_shorter_than_configured_minimum(
    qgis_application, monkeypatch
):
    from maphours.core import tracker as tracker_module

    database = _TrackerDatabase()
    configuration = _TrackerConfiguration()
    configuration.min_session_seconds = 60
    tracker = TimeTracker(database, configuration)
    tracker._project_key = "/projects/harvest.qgz"
    tracker._project_name = "Harvest"
    clock = iter((100.0, 110.0))
    monkeypatch.setattr(tracker_module.time, "monotonic", lambda: next(clock))

    tracker.start()
    tracker.stop()

    assert tracker.state == TrackerState.STOPPED
    assert database.active_cleared is True
    assert database.updated == []
    assert database.completed == []


def test_idle_pause_commits_only_until_configured_threshold(
    qgis_application, monkeypatch
):
    from maphours.core import tracker as tracker_module

    database = _TrackerDatabase()
    configuration = _TrackerConfiguration()
    configuration.idle_timeout_minutes = 1
    tracker = TimeTracker(database, configuration)
    tracker._project_key = "/projects/harvest.qgz"
    tracker._project_name = "Harvest"
    clock = iter((100.0, 195.0))
    monkeypatch.setattr(tracker_module.time, "monotonic", lambda: next(clock))

    tracker.start()
    tracker._last_activity_ts = 130.0
    tracker._check_idle()

    assert tracker.state == TrackerState.PAUSED
    assert tracker.pause_reason == "idle"
    assert database.completed[-1][-1] == 90


def test_save_as_does_not_move_history_from_saved_project(
    qgis_application, monkeypatch
):
    from maphours.core import tracker as tracker_module

    database = _TrackerDatabase()
    tracker = TimeTracker(database, _TrackerConfiguration())
    tracker._project_key = "/projects/original.qgz"
    tracker._project_name = "Original"
    monkeypatch.setattr(tracker_module, "current_project_name", lambda: "Copy")

    tracker.on_project_saved("/projects/copy.qgz")

    assert database.migrations == []
    assert tracker.project_key == normalize_project_path("/projects/copy.qgz")
    assert tracker.project_name == "Copy"


def test_new_unsaved_projects_receive_distinct_keys(qgis_application):
    from qgis.core import QgsProject

    QgsProject.instance().clear()
    tracker = TimeTracker(_TrackerDatabase(), _TrackerConfiguration())

    tracker.load_project(force_new_unsaved=True)
    first_key = tracker.project_key
    tracker.load_project(force_new_unsaved=True)

    assert first_key.startswith("__unsaved__:")
    assert tracker.project_key.startswith("__unsaved__:")
    assert tracker.project_key != first_key


def test_toolbar_defaults_to_english_and_supports_portuguese(qgis_application):
    from maphours.ui.toolbar_widget import TrackerWidget

    database = _TrackerDatabase()
    tracker = TimeTracker(database, _TrackerConfiguration())
    tracker._project_key = "/projects/harvest.qgz"
    tracker._project_name = "Harvest"
    english = _TrackerConfiguration()
    english.language = "en"

    widget = TrackerWidget(tracker, database, english)

    assert widget._btn_toggle.toolTip().startswith("Start")
    assert widget._btn_stop.toolTip() == "End session"
    assert not widget._btn_toggle.icon().isNull()
    assert not widget._btn_stop.icon().isNull()

    tracker._state = TrackerState.PAUSED
    tracker._pause_reason = "idle"
    widget._apply_state(TrackerState.PAUSED)
    assert widget._status_lbl.text() == "Pause: inactivity"

    english.language = "pt"
    widget._refresh_visibility()
    assert widget._status_lbl.text() == "Pausa: inatividade"
    widget.deleteLater()


def test_statistics_items_sort_by_numeric_value(qgis_application):
    from maphours.ui.table_helpers import SortItem

    short = SortItem("99:00:00", 99 * 3600)
    long = SortItem("100:00:00", 100 * 3600)

    assert short < long


def test_focus_filter_ignores_internal_window_changes(qgis_application):
    from maphours import maphours_plugin

    class Tracker:
        state = TrackerState.RUNNING
        pauses = []

        def pause(self, reason="manual"):
            self.pauses.append(reason)

    class Configuration:
        pause_on_focus_loss = True

    class Event:
        def __init__(self, event_type):
            self._event_type = event_type

        def type(self):
            return self._event_type

    tracker = Tracker()
    event_filter = maphours_plugin._WindowFilter(tracker, Configuration())
    window_event = next(iter(maphours_plugin._ev("WindowDeactivate")))
    application_event = next(iter(maphours_plugin._ev("ApplicationDeactivate")))

    event_filter.eventFilter(None, Event(window_event))
    assert tracker.pauses == []

    event_filter.eventFilter(None, Event(application_event))
    assert tracker.pauses == ["focus"]


def test_numeric_settings_are_clamped(monkeypatch):
    from maphours.core import settings as settings_module

    values = {
        "idle_timeout_minutes": 9999,
        "min_session_seconds": -10,
        "daily_goal_hours": 99,
    }
    monkeypatch.setattr(settings_module, "_get", values.get)
    settings = settings_module.TrackerSettings()

    assert settings.idle_timeout_minutes == 480
    assert settings.min_session_seconds == 0
    assert settings.daily_goal_hours == 16


def test_language_setting_defaults_to_english_and_normalizes_portuguese(monkeypatch):
    from maphours.core import settings as settings_module

    values = {}
    writes = []
    monkeypatch.setattr(settings_module, "_get", values.get)
    monkeypatch.setattr(
        settings_module, "_set", lambda key, value: writes.append((key, value))
    )
    settings = settings_module.TrackerSettings()

    assert settings.language == "en"
    settings.language = "pt-BR"
    assert writes == [("language", "pt")]


def test_settings_dialog_exposes_and_saves_language_choice(qgis_application):
    from maphours.ui.settings_dialog import SettingsDialog

    class Tracker:
        def apply_idle_setting(self):
            pass

        def apply_project_name_setting(self):
            pass

    settings = _TrackerConfiguration()
    dialog = SettingsDialog(settings, Tracker())

    assert dialog._language_combo.currentData() == "en"
    dialog._language_combo.setCurrentIndex(
        dialog._language_combo.findData("pt")
    )
    dialog._save()

    assert settings.language == "pt"
    dialog.deleteLater()


class _PluginPersistence:
    def __init__(self):
        self.closed = False

    def get_project_seconds(self, _project_key):
        return 0

    def get_today_seconds(self):
        return 0

    def consume_recovery_errors(self):
        return []

    def close(self):
        self.closed = True


class _PluginInterface:
    def __init__(self):
        from qgis.PyQt.QtWidgets import QMainWindow

        self.window = QMainWindow()

    def mainWindow(self):
        return self.window

    def addToolBar(self, name):
        from qgis.PyQt.QtWidgets import QToolBar

        toolbar = QToolBar(name, self.window)
        self.window.addToolBar(toolbar)
        return toolbar


def test_plugin_lifecycle_removes_toolbar_filters_and_database(
    qgis_application, monkeypatch
):
    from maphours import maphours_plugin

    monkeypatch.setattr(
        maphours_plugin, "PersistenceManager", _PluginPersistence
    )
    plugin = maphours_plugin.MapHoursPlugin(_PluginInterface())

    plugin.initGui()
    database = plugin._db
    plugin.open_tool()
    plugin._on_cleared()

    assert plugin._toolbar.objectName() == "MapHoursToolBar"
    assert plugin._widget is not None
    assert plugin._tracker.project_key.startswith("__unsaved__:")
    plugin.unload()
    assert plugin._toolbar is None
    assert plugin._widget is None
    assert plugin._tracker is None
    assert plugin._act_filter is None
    assert plugin._win_filter is None
    assert database.closed is True


def _real_tracker(tmp_path, **options):
    database = PersistenceManager(str(tmp_path / "profile"))
    configuration = _TrackerConfiguration()
    for name, value in options.items():
        setattr(configuration, name, value)
    tracker = TimeTracker(database, configuration)
    tracker._project_key = "/projects/harvest.qgz"
    tracker._project_name = "Harvest title"
    return database, tracker


def test_project_title_survives_session_end(qgis_application, tmp_path):
    database, tracker = _real_tracker(tmp_path)
    tracker.start()
    tracker._session_start_ts -= 50
    tracker.stop()

    assert database.get_all_projects()[0]["project_name"] == "Harvest title"
    database.close()


def test_delete_session_updates_the_local_days_it_was_recorded_on(tmp_path):
    database = PersistenceManager(str(tmp_path / "profile"))
    local_tz = datetime.now().astimezone().tzinfo
    for hour in (0, 12, 23):
        start = datetime.combine(date.today(), time(hour, 59, 30), tzinfo=local_tz)
        database.end_active_session(
            "/projects/harvest.qgz", start.astimezone(timezone.utc).isoformat(), 90
        )
    for session in database.get_sessions():
        database.delete_session(session["id"])

    remaining = database._conn.execute("SELECT SUM(day_seconds) FROM daily_totals")
    assert remaining.fetchone()[0] == 0
    database.close()


@pytest.mark.parametrize("running", [False, True])
def test_deleted_time_does_not_return(qgis_application, tmp_path, running):
    database, tracker = _real_tracker(tmp_path)
    tracker.start()
    tracker._session_start_ts -= 1000
    tracker.pause()
    if running:
        tracker.start()

    database.delete_session(database.get_sessions()[0]["id"])
    tracker.sync_base_seconds()
    assert tracker.current_seconds() <= 1
    if not running:
        tracker.start()
    tracker._session_start_ts -= 10
    tracker.stop()

    assert 10 <= database.get_project_seconds("/projects/harvest.qgz") <= 12
    database.close()


def test_activity_after_sleep_does_not_count_the_gap(qgis_application, tmp_path):
    database, tracker = _real_tracker(tmp_path, idle_timeout_minutes=10)
    tracker.start()
    tracker._session_start_ts -= 8 * 3600
    tracker._last_activity_ts -= 8 * 3600
    tracker.record_activity()

    assert tracker.state == TrackerState.PAUSED
    assert tracker.pause_reason == "idle"
    assert 599 <= tracker.current_seconds() <= 601
    database.close()


def test_opening_project_does_not_create_phantom_records(
    qgis_application, tmp_path
):
    from qgis.core import QgsProject

    from maphours.maphours_plugin import MapHoursPlugin

    database, tracker = _real_tracker(tmp_path, auto_start_on_open=True)
    plugin = MapHoursPlugin(None)
    plugin._tracker = tracker
    plugin._cfg = tracker._cfg
    project = QgsProject.instance()
    project_path = str(tmp_path / "map.qgz")
    assert project.write(project_path)
    project.cleared.connect(plugin._on_cleared)
    project.readProject.connect(plugin._on_read)
    try:
        assert project.read(project_path)
        qgis_application.processEvents()
        assert tracker.state == TrackerState.RUNNING
        assert tracker.project_key == normalize_project_path(project_path)
        assert database.get_all_projects() == []

        project.clear()
        assert tracker.state == TrackerState.STOPPED
        qgis_application.processEvents()
        assert tracker.state == TrackerState.RUNNING
        assert tracker.project_key.startswith("__unsaved__:")
    finally:
        project.cleared.disconnect(plugin._on_cleared)
        project.readProject.disconnect(plugin._on_read)
        tracker.stop()
        database.close()


def test_heatmap_refresh_replaces_cells(qgis_application, tmp_path):
    from qgis.PyQt.QtWidgets import QLabel

    from maphours.ui.stats_dialog import StatsDialog

    database = PersistenceManager(str(tmp_path / "profile"))
    dialog = StatsDialog(database, settings=_TrackerConfiguration())
    before = len(dialog._heat_container.findChildren(QLabel))
    dialog._load_data()

    assert len(dialog._heat_container.findChildren(QLabel)) == before
    dialog.deleteLater()
    database.close()


def test_messages_are_plain_text_and_dates_follow_language():
    from maphours.core.i18n import _PT
    from maphours.ui.stats_dialog import _display_datetime

    assert not any("<b>" in text for pair in _PT.items() for text in pair)
    assert _display_datetime("2026-07-23T10:00:00", "en").startswith("2026-07-23")
    assert _display_datetime("2026-07-23T10:00:00", "pt").startswith("23/07/2026")


def test_session_end_is_atomic(qgis_application, tmp_path, monkeypatch):
    database, tracker = _real_tracker(tmp_path)
    tracker.start()
    tracker._session_start_ts -= 100

    def fail(*_args):
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(database, "_add_daily_buckets", fail)
        with pytest.raises(sqlite3.OperationalError):
            tracker.pause()

    assert database.get_project_seconds("/projects/harvest.qgz") == 0
    assert database.get_sessions() == []
    active = database._conn.execute("SELECT instance_id FROM instance_sessions").fetchone()
    assert active is not None
    assert tracker.state == TrackerState.RUNNING

    tracker.stop()
    assert 100 <= database.get_project_seconds("/projects/harvest.qgz") <= 101
    assert len(database.get_sessions()) == 1
    database.close()


@pytest.mark.skipif(
    not hasattr(time_module, "tzset"), reason="requires a configurable time zone"
)
def test_daily_split_uses_the_offset_of_the_session_date(monkeypatch):
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "America/New_York")
            time_module.tzset()
            summer = _split_daily_seconds("2026-07-23T03:30:00+00:00", 3600)
            winter = _split_daily_seconds("2026-01-23T04:30:00+00:00", 3600)
    finally:
        time_module.tzset()

    assert summer == [("2026-07-22", 1800), ("2026-07-23", 1800)]
    assert winter == [("2026-01-22", 1800), ("2026-01-23", 1800)]


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 35), reason="requires DROP COLUMN"
)
def test_failed_migration_rolls_back_schema_changes(tmp_path, monkeypatch):
    profile = str(tmp_path / "profile")
    database = PersistenceManager(profile)
    _record_session(database, "/projects/harvest.qgz", 30)
    database._conn.execute("ALTER TABLE projects DROP COLUMN counter_baseline")
    database._conn.execute("UPDATE schema_version SET version=4")
    database._conn.commit()
    database.close()

    def fail(_self):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(PersistenceManager, "_reconcile_legacy_project_totals", fail)
        with pytest.raises(RuntimeError, match="interrupted"):
            PersistenceManager(profile)

    connection = sqlite3.connect(tmp_path / "profile" / "maphours.db")
    columns = [row[1] for row in connection.execute("PRAGMA table_info(projects)")]
    version = connection.execute("SELECT version FROM schema_version").fetchone()[0]
    connection.close()
    assert "counter_baseline" not in columns
    assert version == 4

    migrated = PersistenceManager(profile)
    assert migrated.get_project_seconds("/projects/harvest.qgz") == 30
    migrated.close()


def _plugin_following_project_signals(tracker):
    from qgis.core import QgsProject

    from maphours.maphours_plugin import MapHoursPlugin

    plugin = MapHoursPlugin(None)
    plugin._tracker = tracker
    plugin._cfg = tracker._cfg
    project = QgsProject.instance()
    project.clear()
    project.cleared.connect(plugin._on_cleared)
    project.readProject.connect(plugin._on_read)
    project.projectSaved.connect(plugin._on_saved)

    def disconnect():
        project.cleared.disconnect(plugin._on_cleared)
        project.readProject.disconnect(plugin._on_read)
        project.projectSaved.disconnect(plugin._on_saved)

    return project, disconnect


@pytest.mark.parametrize("extension", ["qgs", "qgz"])
def test_failed_save_keeps_history_until_a_save_succeeds(
    qgis_application, tmp_path, extension
):
    database, tracker = _real_tracker(tmp_path)
    project, disconnect = _plugin_following_project_signals(tracker)
    try:
        tracker.load_project(force_new_unsaved=True)
        unsaved_key = tracker.project_key
        tracker.start()
        tracker._session_start_ts -= 100
        tracker.pause()

        assert not project.write(str(tmp_path / "missing" / f"map.{extension}"))
        qgis_application.processEvents()
        assert tracker.project_key == unsaved_key
        assert database.get_project_seconds(unsaved_key) >= 100

        saved_path = str(tmp_path / f"map.{extension}")
        assert project.write(saved_path)
        qgis_application.processEvents()
        assert tracker.project_key == normalize_project_path(saved_path)
        assert database.get_project_seconds(saved_path) >= 100
        assert database.get_project_seconds(unsaved_key) == 0
    finally:
        disconnect()
        database.close()


def test_save_followed_by_new_project_keeps_history(qgis_application, tmp_path):
    database, tracker = _real_tracker(tmp_path)
    project, disconnect = _plugin_following_project_signals(tracker)
    try:
        tracker.load_project(force_new_unsaved=True)
        tracker.start()
        tracker._session_start_ts -= 100
        project.setTitle("Harvest map")
        saved_path = str(tmp_path / "map.qgz")
        assert project.write(saved_path)
        project.clear()
        qgis_application.processEvents()

        records = database.get_all_projects()
        assert [row["project_path"] for row in records] == [
            normalize_project_path(saved_path)
        ]
        assert records[0]["project_name"] == "Harvest map"
        assert records[0]["total_seconds"] >= 100
        assert tracker.project_key.startswith("__unsaved__:")
    finally:
        disconnect()
        database.close()


def test_heartbeat_after_sleep_does_not_extend_recoverable_session(
    qgis_application, tmp_path
):
    database, tracker = _real_tracker(tmp_path, idle_timeout_minutes=10)
    tracker.start()
    tracker._session_start_ts -= 8 * 3600
    tracker._last_activity_ts -= 8 * 3600
    tracker._heartbeat()

    assert tracker.state == TrackerState.PAUSED
    active = database._conn.execute("SELECT instance_id FROM instance_sessions").fetchone()
    assert active is None
    assert 599 <= database.get_sessions()[0]["duration_seconds"] <= 601
    database.close()


def test_first_save_keeps_the_running_session(qgis_application, tmp_path):
    profile = str(tmp_path / "profile")
    database, tracker = _real_tracker(tmp_path, min_session_seconds=60)
    tracker._project_key = "__unsaved__:new"
    completed = []
    tracker.session_completed.connect(completed.append)
    tracker.start()
    tracker._session_start_ts -= 50
    tracker.on_project_saved("/projects/new.qgz", "New")

    assert tracker.state == TrackerState.RUNNING
    assert completed == []
    active = database._conn.execute("SELECT project_path FROM instance_sessions")
    assert active.fetchone()[0] == normalize_project_path("/projects/new.qgz")
    tracker._session_start_ts -= 50
    tracker.stop()
    assert 100 <= database.get_project_seconds("/projects/new.qgz") <= 101
    assert len(database.get_sessions()) == 1
    database.close()
    PersistenceManager(profile).close()


def test_save_as_records_short_time_on_the_original_file(
    qgis_application, tmp_path
):
    database, tracker = _real_tracker(tmp_path, min_session_seconds=60)
    tracker.start()
    tracker._session_start_ts -= 50
    tracker.on_project_saved("/projects/copy.qgz", "Copy")

    assert tracker.state == TrackerState.RUNNING
    assert 50 <= database.get_project_seconds("/projects/harvest.qgz") <= 51
    assert tracker.current_seconds() <= 1
    tracker.stop()
    database.close()


def test_database_error_during_recovery_keeps_session_for_retry(
    tmp_path, monkeypatch
):
    profile = str(tmp_path / "profile")
    database = PersistenceManager(profile)
    database.begin_active_session("/projects/harvest.qgz", 0)
    database._conn.execute(
        "UPDATE instance_sessions SET start_time='2026-07-23T10:00:00+00:00', "
        "last_heartbeat='2026-07-23T10:05:00+00:00'"
    )
    database._conn.commit()
    database.close()

    def fail(*_args):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(PersistenceManager, "_add_daily_buckets", fail)
        with pytest.raises(sqlite3.OperationalError):
            PersistenceManager(profile)

    recovered = PersistenceManager(profile)
    assert recovered.get_project_seconds("/projects/harvest.qgz") == 300
    assert recovered.get_recovery_errors() == []
    recovered.close()


def _age_running_session(database, start, heartbeat):
    database._conn.execute(
        "UPDATE instance_sessions SET start_time=?, last_heartbeat=? "
        "WHERE instance_id=?",
        (start, heartbeat, database._instance_id),
    )
    database._conn.commit()


def test_second_window_does_not_recover_a_live_session(tmp_path):
    profile = str(tmp_path / "profile")
    first = PersistenceManager(profile)
    first.begin_active_session("/projects/harvest.qgz")
    start = "2026-07-23T10:00:00+00:00"
    _age_running_session(first, start, "2026-07-23T11:00:00+00:00")

    second = PersistenceManager(profile)
    assert second.get_sessions() == []
    assert second.is_tracked_elsewhere("/projects/harvest.qgz")
    assert not first.is_tracked_elsewhere("/projects/harvest.qgz")

    started = second.begin_active_session("/projects/harvest.qgz")
    assert second.end_active_session("/projects/harvest.qgz", started, 60) == 60
    assert first.end_active_session("/projects/harvest.qgz", start, 3600) == 3660
    assert len(first.get_sessions()) == 2
    first.close()
    second.close()
    assert list((tmp_path / "profile").glob("instance-*.lock")) == []


def test_session_of_a_crashed_window_is_recovered_once(tmp_path):
    profile = str(tmp_path / "profile")
    alive = PersistenceManager(profile)
    crashed = PersistenceManager(profile)
    crashed.begin_active_session("/projects/harvest.qgz")
    _age_running_session(
        crashed, "2026-07-23T10:00:00+00:00", "2026-07-23T10:05:00+00:00"
    )
    crashed._conn.close()
    crashed._conn = None
    crashed._instance_lock._handle.close()  # what the system does after a crash
    crashed._instance_lock = None

    for _ in range(2):
        reopened = PersistenceManager(profile)
        assert reopened.get_project_seconds("/projects/harvest.qgz") == 300
        assert len(reopened.get_sessions()) == 1
        reopened.close()
    alive.close()


def test_storage_project_keys_are_stable_and_never_keep_credentials():
    key = normalize_project_path(
        "postgresql://mary:s3cret@DB.local:5432?sslmode=disable&authcfg=abc123"
        "&user=x&password=y&dbname=gis&schema=public&project=Map%20A%2BB"
    )
    assert key == (
        "postgresql://db.local:5432?dbname=gis&project=Map%20A%2BB&schema=public"
    )
    assert normalize_project_path(key) == key

    package = normalize_project_path(
        "geopackage:/data/sub/../Base.gpkg?projectName=My%20Map"
    )
    assert "sub" not in package
    assert package.endswith("?projectname=My%20Map")
    assert normalize_project_path(package) == package
    windows = normalize_project_path("geopackage:/C:/Data/Base.gpkg?projectName=A")
    assert windows == "geopackage:c:\\data\\base.gpkg?projectname=A"
    assert normalize_project_path(windows) == windows


def test_geopackage_project_is_tracked_like_a_file(qgis_application, tmp_path):
    from qgis.core import (
        QgsCoordinateTransformContext,
        QgsVectorFileWriter,
        QgsVectorLayer,
    )

    package = tmp_path / "data.gpkg"
    layer = QgsVectorLayer("Point?field=a:int", "points", "memory")
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, str(package), QgsCoordinateTransformContext(), options
    )
    uri = f"geopackage:{package.as_posix()}?projectName=My%20Map"

    database, tracker = _real_tracker(tmp_path)
    project, disconnect = _plugin_following_project_signals(tracker)
    try:
        tracker.load_project(force_new_unsaved=True)
        tracker.start()
        tracker._session_start_ts -= 100
        assert not project.write(uri.replace("data.gpkg", "missing/x.gpkg"))
        qgis_application.processEvents()
        assert tracker.project_key.startswith("__unsaved__:")

        assert project.write(uri)
        qgis_application.processEvents()
        assert tracker.project_key == normalize_project_path(uri)
        tracker.stop()
        project.clear()
        assert project.read(uri)
        assert tracker.project_key == normalize_project_path(uri)
        assert tracker.current_seconds() >= 100
        assert database.get_all_projects()[0]["project_name"] == "My Map"
    finally:
        disconnect()
        project.clear()
        database.close()


@pytest.mark.parametrize("automatic", [False, True])
def test_return_after_idle_offers_or_resumes(qgis_application, tmp_path, automatic):
    database, tracker = _real_tracker(
        tmp_path, idle_timeout_minutes=10, auto_resume_after_idle=automatic
    )
    offers = []
    tracker.returned_from_idle.connect(lambda: offers.append(True))
    tracker.start()
    tracker._session_start_ts -= 3600
    tracker._last_activity_ts -= 3600
    tracker._check_idle()
    assert tracker.state == TrackerState.PAUSED
    tracker.record_activity()
    tracker.record_activity()

    if automatic:
        assert tracker.state == TrackerState.RUNNING
        assert offers == []
    else:
        assert tracker.state == TrackerState.PAUSED
        assert offers == [True]
        tracker.resume()
        assert tracker.state == TrackerState.RUNNING
    assert 600 <= tracker.current_seconds() <= 601
    tracker.pause()
    tracker.record_activity()
    assert tracker.state == TrackerState.PAUSED
    database.close()


def test_resume_message_button_and_dismissal(
    qgis_application, tmp_path, monkeypatch
):
    from qgis.gui import QgsMessageBar
    from qgis.PyQt.QtWidgets import QPushButton

    from maphours.ui import toolbar_widget

    class Interface:
        bar = QgsMessageBar()

        def messageBar(self):
            return self.bar

    interface = Interface()
    monkeypatch.setattr(toolbar_widget, "iface", interface)
    database, tracker = _real_tracker(tmp_path, idle_timeout_minutes=10)
    widget = toolbar_widget.TrackerWidget(tracker, database, tracker._cfg)
    tracker.start()
    tracker._session_start_ts -= 3600
    tracker._last_activity_ts -= 3600
    tracker.record_activity()

    message = widget._resume_message
    assert message is not None
    button = next(
        item for item in message.findChildren(QPushButton) if item.text() == "Resume"
    )
    button.click()
    assert tracker.state == TrackerState.RUNNING
    assert widget._resume_message is None
    tracker.stop()
    widget.deleteLater()
    database.close()


def test_period_report_groups_filters_and_exports(qgis_application, tmp_path):
    from qgis.PyQt.QtCore import QDate

    from maphours.core.report import write_report_csv
    from maphours.ui.report_tab import ReportTab

    database, tracker = _real_tracker(tmp_path)
    noon = datetime.combine(date(2026, 7, 10), time(12)).astimezone()
    for days, path, seconds in (
        (0, "/projects/a.qgz", 3600),
        (0, "/projects/b.qgz", 1800),
        (1, "/projects/a.qgz", 900),
        (40, "/projects/a.qgz", 7200),
    ):
        start = (noon + timedelta(days=days)).isoformat()
        database.end_active_session(path, start, seconds)

    report = ReportTab(database, tracker, "pt")
    report._start.setDate(QDate(2026, 7, 1))
    report._end.setDate(QDate(2026, 7, 31))
    assert report._period.currentData() == "custom"
    assert [(g["project_name"], g["seconds"]) for g in report._groups] == [
        ("a", 4500),
        ("b", 1800),
    ]
    assert report._total.text() == "Total no período: 01:45:00 (1,75 h)"

    report._grouping.setCurrentIndex(report._grouping.findData("day"))
    assert [(g["date"], g["seconds"]) for g in report._groups] == [
        ("2026-07-10", 5400),
        ("2026-07-11", 900),
    ]
    assert report._table.item(0, 0).text() == "10/07/2026"

    second_project = normalize_project_path("/projects/b.qgz")
    report._project.setCurrentIndex(report._project.findData(second_project))
    assert [g["seconds"] for g in report._groups] == [1800]
    report.reload()
    assert report._project.currentData() == second_project

    output = tmp_path / "report.csv"
    write_report_csv(str(output), report._groups, "day")
    assert output.read_text(encoding="utf-8-sig").splitlines() == [
        "date,seconds,time_hms,hours",
        "2026-07-10,1800,00:30:00,0.50",
    ]
    report.deleteLater()
    database.close()


def test_report_includes_the_running_session(qgis_application, tmp_path):
    from maphours.ui.report_tab import ReportTab

    database, tracker = _real_tracker(tmp_path)
    tracker.start()
    tracker._session_start_ts -= 30
    report = ReportTab(database, tracker)
    assert 30 <= sum(group["seconds"] for group in report._groups) <= 31
    tracker.stop()
    report.deleteLater()
    database.close()


def test_report_periods():
    from maphours.ui.report_tab import period_dates

    today = date(2026, 3, 4)
    assert period_dates("week", today) == (date(2026, 3, 2), today)
    assert period_dates("month", today) == (date(2026, 3, 1), today)
    assert period_dates("last_month", today) == (date(2026, 2, 1), date(2026, 2, 28))
    assert period_dates("year", today) == (date(2026, 1, 1), today)


def test_statistics_show_the_newest_sessions_first(qgis_application, tmp_path):
    from maphours.ui.stats_dialog import StatsDialog

    database = PersistenceManager(str(tmp_path / "profile"))
    for day, name in ((10, "b"), (12, "c"), (11, "a")):
        database.end_active_session(
            f"/projects/{name}.qgz", f"2026-07-{day}T12:00:00+00:00", 60
        )
    dialog = StatsDialog(database, settings=_TrackerConfiguration())
    for table in (dialog._recent_tbl, dialog._sess_tbl):
        assert [table.item(row, 0).text() for row in range(3)] == ["c", "a", "b"]
    dialog.deleteLater()
    database.close()


def test_footer_total_follows_the_running_session(qgis_application, tmp_path):
    from maphours.ui.stats_dialog import StatsDialog

    database, tracker = _real_tracker(tmp_path)
    tracker.start()
    dialog = StatsDialog(database, tracker, _TrackerConfiguration())
    tracker._session_start_ts -= 3600
    dialog._refresh_live_kpis()
    total = dialog._kpi_total._value_label.text()
    assert total.startswith("01:00:0")
    assert total in dialog._lbl_grand_total.text()
    tracker.stop()
    dialog.deleteLater()
    database.close()


def test_previous_database_is_imported_once_and_left_unchanged(tmp_path):
    previous = PersistenceManager(str(tmp_path / "time_tracker"))
    _record_session(previous, "/projects/harvest.qgz", 120)
    previous.close()
    legacy_path = tmp_path / "time_tracker" / "time_tracker.db"
    (tmp_path / "time_tracker" / "maphours.db").rename(legacy_path)
    original = legacy_path.read_bytes()

    profile = str(tmp_path / "maphours")
    (tmp_path / "maphours").mkdir()
    (tmp_path / "maphours" / "maphours.db.importing").write_bytes(b"interrupted")
    database = PersistenceManager(profile, str(legacy_path))
    assert database.get_project_seconds("/projects/harvest.qgz") == 120
    _record_session(database, "/projects/harvest.qgz", 30)
    database.close()

    reopened = PersistenceManager(profile, str(legacy_path))
    assert reopened.get_project_seconds("/projects/harvest.qgz") == 150
    reopened.close()
    assert legacy_path.read_bytes() == original
    assert not (tmp_path / "maphours" / "maphours.db.importing").exists()


def test_previous_settings_are_used_until_changed(tmp_path, monkeypatch):
    from qgis.PyQt.QtCore import QSettings

    from maphours.core import settings as settings_module

    path = str(tmp_path / "settings.ini")
    ini_format = getattr(QSettings, "Format", QSettings).IniFormat
    monkeypatch.setattr(
        settings_module, "_qs", lambda: QSettings(path, ini_format)
    )
    previous = QSettings(path, ini_format)
    previous.setValue("TimeTrackerPlugin/idle_timeout_minutes", 20)
    previous.setValue("TimeTrackerPlugin/auto_start_on_open", True)
    previous.sync()

    settings = settings_module.TrackerSettings()
    assert settings.idle_timeout_minutes == 20
    assert settings.auto_start_on_open is True
    assert settings.min_session_seconds == 60
    settings.idle_timeout_minutes = 5
    assert settings.idle_timeout_minutes == 5
    assert QSettings(path, ini_format).value(
        "TimeTrackerPlugin/idle_timeout_minutes", type=int
    ) == 20
