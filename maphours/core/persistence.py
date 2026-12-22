"""
SQLite-backed persistence layer — QGIS 4 / Qt 6 compatible.

Tables:
  projects         - one row per project; stores cumulative total_seconds.
  sessions         - one row per tracked work session; used for history & export.
  instance_sessions- running session of each open QGIS window, updated by the
                     heartbeat so that a crash loses at most 5 s of tracking.
  active_session   - single running session written by versions up to 0.4; only
                     read here, to recover sessions left by those versions.
  daily_totals     - materialised daily aggregates for the heatmap/chart view.
  recovery_errors  - invalid sessions preserved for diagnosis.

Schema migration
----------------
  A versioned backup is created before _init_schema()/_migrate(). Each step runs
  in its own transaction. instance_sessions is an additive table, so the schema
  version is unchanged and older versions can still open the database.

Several QGIS windows
--------------------
  Each window holds a file lock for as long as it is open. The operating system
  releases it even after a crash, so a session is recovered only when its window
  is really gone. A second lock serialises startup (migration and recovery).

WAL journal mode is set so SQLite never writes partial pages to the main db
file; a hard kill cannot corrupt the database.
"""

import csv
import json
import logging
import os
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone

from .locks import FileLock
from .project_keys import normalize_project_path, project_name_from_key

_LOG = logging.getLogger(__name__)

# Older versions wrote a heartbeat every 5 s.
_LEGACY_ALIVE_SECONDS = 30

# ── helpers ────────────────────────────────────────────────────────────────────


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> str:
    return date.today().isoformat()


def _fmt(secs: int) -> str:
    h, rem = divmod(int(secs), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _split_daily_seconds(start_time_iso: str, duration_seconds: int):
    """Split a duration between calendar days in the local time zone."""
    remaining = max(0, int(duration_seconds))
    if remaining == 0:
        return []

    # astimezone() without arguments applies the offset valid at each instant,
    # so dates under a different daylight-saving offset are split correctly.
    cursor = _parse_timestamp(start_time_iso).astimezone()
    buckets = []
    while remaining > 0:
        next_day = cursor.date() + timedelta(days=1)
        midnight = datetime.combine(next_day, datetime.min.time()).astimezone()
        until_midnight = max(1, int(midnight.timestamp() - cursor.timestamp()))
        allocated = min(remaining, until_midnight)
        buckets.append((cursor.date().isoformat(), allocated))
        cursor = datetime.fromtimestamp(
            cursor.timestamp() + allocated, tz=timezone.utc
        ).astimezone()
        remaining -= allocated
    return buckets


# ── main class ─────────────────────────────────────────────────────────────────


class PersistenceManager:

    # Current schema version — bump when adding new migrations.
    _SCHEMA_VERSION = 8

    def __init__(self, data_dir=None, legacy_db_path=None):
        if data_dir is None:
            from qgis.core import QgsApplication

            profile_dir = QgsApplication.qgisSettingsDirPath()
            data_dir = os.path.join(profile_dir, "maphours")
            legacy_db_path = os.path.join(
                profile_dir, "time_tracker", "time_tracker.db"
            )
        os.makedirs(data_dir, exist_ok=True)
        self._data_dir = data_dir
        self._instance_id = uuid.uuid4().hex
        self._instance_lock = None
        self._db_path = os.path.join(data_dir, "maphours.db")
        self._conn: sqlite3.Connection = None
        startup_lock = FileLock(os.path.join(data_dir, "startup.lock"))
        if not startup_lock.acquire(timeout=10):
            raise RuntimeError(
                "Another QGIS window is still opening the MapHours database. "
                "Try again in a moment."
            )
        try:
            instance_lock = FileLock(self._instance_lock_path(self._instance_id))
            if not instance_lock.acquire():
                raise RuntimeError("Could not lock the MapHours instance file.")
            self._instance_lock = instance_lock
            self._import_legacy_database(legacy_db_path)
            self._database_existed = os.path.isfile(self._db_path)
            self._open()
            self._backup_before_migration()
            self._init_schema()
            self._migrate()
            self._validate_integrity()
            self._recover_crashed_sessions()
        except Exception:
            self.close()
            raise
        finally:
            startup_lock.release()

    def _instance_lock_path(self, instance_id: str) -> str:
        return os.path.join(self._data_dir, f"instance-{instance_id}.lock")

    def _import_legacy_database(self, legacy_db_path):
        """
        Copy the database of versions up to 0.5.0 on the first start.
        The original is never changed, and the copy only becomes visible once it
        is complete, so an interrupted import is simply repeated.
        """
        if (
            not legacy_db_path
            or os.path.exists(self._db_path)
            or not os.path.isfile(legacy_db_path)
        ):
            return
        partial_path = f"{self._db_path}.importing"
        if os.path.exists(partial_path):
            os.remove(partial_path)
        source = sqlite3.connect(legacy_db_path)
        target = sqlite3.connect(partial_path)
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        os.replace(partial_path, self._db_path)

    # ── connection ─────────────────────────────────────────────────────────────

    def _open(self):
        self._conn = sqlite3.connect(self._db_path, check_same_thread=True)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")

    # ── schema ─────────────────────────────────────────────────────────────────

    def _init_schema(self):
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS projects (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                project_path  TEXT    UNIQUE NOT NULL,
                project_name  TEXT    NOT NULL DEFAULT '',
                total_seconds INTEGER NOT NULL DEFAULT 0,
                counter_baseline INTEGER NOT NULL DEFAULT 0,
                created_at    TEXT    NOT NULL,
                last_accessed TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id       INTEGER NOT NULL,
                start_time       TEXT    NOT NULL,
                end_time         TEXT,
                duration_seconds INTEGER NOT NULL DEFAULT 0,
                recovered        INTEGER NOT NULL DEFAULT 0,
                counts_toward_total INTEGER NOT NULL DEFAULT 1,
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS active_session (
                id             INTEGER PRIMARY KEY CHECK (id = 1),
                project_path   TEXT    NOT NULL,
                start_time     TEXT    NOT NULL,
                last_heartbeat TEXT    NOT NULL,
                base_seconds   INTEGER NOT NULL DEFAULT 0,
                min_session_seconds INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS instance_sessions (
                instance_id    TEXT PRIMARY KEY,
                project_path   TEXT    NOT NULL,
                start_time     TEXT    NOT NULL,
                last_heartbeat TEXT    NOT NULL,
                min_session_seconds INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS daily_totals (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                work_date   TEXT    NOT NULL,
                project_id  INTEGER NOT NULL,
                day_seconds INTEGER NOT NULL DEFAULT 0,
                UNIQUE (work_date, project_id),
                FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS recovery_errors (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at    TEXT NOT NULL,
                project_path   TEXT NOT NULL,
                start_time     TEXT,
                last_heartbeat TEXT,
                error_message  TEXT NOT NULL,
                notified       INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_projects_path
                ON projects(project_path);
            CREATE INDEX IF NOT EXISTS idx_sessions_project
                ON sessions(project_id);
            CREATE INDEX IF NOT EXISTS idx_sessions_start
                ON sessions(start_time);
            CREATE INDEX IF NOT EXISTS idx_daily_date
                ON daily_totals(work_date);
        """
        )
        self._conn.commit()

        # Seed schema_version if table is empty
        count = self._conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0]
        if count == 0:
            self._conn.execute("INSERT INTO schema_version (version) VALUES (0)")
            self._conn.commit()

    def _backup_before_migration(self):
        if not self._database_existed:
            return
        try:
            row = self._conn.execute("SELECT version FROM schema_version").fetchone()
            current = int(row["version"]) if row else 0
        except sqlite3.Error:
            current = 0
        if current >= self._SCHEMA_VERSION:
            return
        backup_path = f"{self._db_path}.bak-v{current}"
        if os.path.exists(backup_path):
            return
        backup = sqlite3.connect(backup_path)
        try:
            self._conn.backup(backup)
        finally:
            backup.close()

    def _validate_integrity(self):
        result = self._conn.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise RuntimeError(
                "The MapHours database failed its integrity check: "
                f"{result}. Restore the versioned backup before continuing."
            )

    # ── migrations ─────────────────────────────────────────────────────────────

    def _migrate(self):
        """
        Run all pending schema migrations in order.
        Safe to call repeatedly; each step checks the current version first.
        Preserves all existing data from Qt5/QGIS 3 installs.
        """
        current = self._conn.execute("SELECT version FROM schema_version").fetchone()[
            "version"
        ]
        if current > self._SCHEMA_VERSION:
            raise RuntimeError(
                "The MapHours database was created by a newer version "
                f"(schema {current}; supported: {self._SCHEMA_VERSION})."
            )

        if current < 1:
            # v1 – back-fill daily_totals from existing sessions table
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                rows = self._conn.execute(
                    "SELECT s.project_id, s.start_time, s.duration_seconds "
                    "FROM sessions s WHERE s.duration_seconds > 0"
                ).fetchall()
                for row in rows:
                    work_date = str(row["start_time"])[:10]
                    self._conn.execute(
                        "INSERT INTO daily_totals (work_date, project_id, day_seconds) "
                        "VALUES (?,?,?) "
                        "ON CONFLICT(work_date, project_id) DO UPDATE "
                        "SET day_seconds = day_seconds + excluded.day_seconds",
                        (work_date, row["project_id"], row["duration_seconds"]),
                    )
                self._conn.execute("UPDATE schema_version SET version=1")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            current = 1

        if current < 2:
            # v2 – ensure projects.created_at is never NULL (guard for old rows)
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    "UPDATE projects SET created_at=last_accessed "
                    "WHERE created_at IS NULL OR created_at=''"
                )
                self._conn.execute("UPDATE schema_version SET version=2")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            current = 2

        if current < 3:
            # v3 – allow resetting the timer without deleting the session history.
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                columns = {
                    row["name"]
                    for row in self._conn.execute("PRAGMA table_info(sessions)")
                }
                if "counts_toward_total" not in columns:
                    self._conn.execute(
                        "ALTER TABLE sessions ADD COLUMN "
                        "counts_toward_total INTEGER NOT NULL DEFAULT 1"
                    )
                self._conn.execute("UPDATE schema_version SET version=3")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            current = 3

        if current < 4:
            # v4 – crash recovery also enforces the minimum duration.
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                columns = {
                    row["name"]
                    for row in self._conn.execute("PRAGMA table_info(active_session)")
                }
                if "min_session_seconds" not in columns:
                    self._conn.execute(
                        "ALTER TABLE active_session ADD COLUMN "
                        "min_session_seconds INTEGER NOT NULL DEFAULT 0"
                    )
                self._conn.execute("UPDATE schema_version SET version=4")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            current = 4

        if current < 5:
            # v5 – reconcile resets made by versions that kept the sessions.
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                columns = {
                    row["name"]
                    for row in self._conn.execute("PRAGMA table_info(projects)")
                }
                added_baseline = "counter_baseline" not in columns
                if added_baseline:
                    self._conn.execute(
                        "ALTER TABLE projects ADD COLUMN "
                        "counter_baseline INTEGER NOT NULL DEFAULT 0"
                    )
                    self._reconcile_legacy_project_totals()
                self._conn.execute("UPDATE schema_version SET version=5")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            current = 5

        if current < 6:
            # v6 – merge equivalent paths, especially on Windows.
            self._commit_migration(6, self._normalize_all_project_paths)
            current = 6

        if current < 7:
            # _init_schema creates recovery_errors in older databases.
            self._commit_migration(7)
            current = 7

        if current < 8:
            self._commit_migration(8, self._ensure_recovery_notified_column)

    def _commit_migration(self, version: int, operation=None):
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            if operation is not None:
                operation()
            self._conn.execute("UPDATE schema_version SET version=?", (version,))
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def _normalize_all_project_paths(self):
        self._normalize_existing_project_paths()
        active = self._conn.execute(
            "SELECT project_path FROM active_session WHERE id=1"
        ).fetchone()
        if active:
            self._conn.execute(
                "UPDATE active_session SET project_path=? WHERE id=1",
                (normalize_project_path(active["project_path"]),),
            )

    def _ensure_recovery_notified_column(self):
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(recovery_errors)")
        }
        if "notified" not in columns:
            self._conn.execute(
                "ALTER TABLE recovery_errors ADD COLUMN "
                "notified INTEGER NOT NULL DEFAULT 0"
            )

    def _normalize_existing_project_paths(self):
        projects = self._conn.execute(
            "SELECT id, project_path FROM projects ORDER BY id"
        ).fetchall()
        groups = {}
        for project in projects:
            normalized = normalize_project_path(project["project_path"])
            groups.setdefault(normalized, []).append(project)

        for normalized, rows in groups.items():
            keeper = next(
                (row for row in rows if row["project_path"] == normalized), rows[0]
            )
            for row in rows:
                if row["id"] != keeper["id"]:
                    self._merge_project_rows(row["id"], keeper["id"])
            self._conn.execute(
                "UPDATE projects SET project_path=? WHERE id=?",
                (normalized, keeper["id"]),
            )

    def _merge_project_rows(self, source_id: int, target_id: int):
        source = self._conn.execute(
            "SELECT total_seconds, counter_baseline FROM projects WHERE id=?",
            (source_id,),
        ).fetchone()
        target = self._conn.execute(
            "SELECT total_seconds, counter_baseline FROM projects WHERE id=?",
            (target_id,),
        ).fetchone()
        self._conn.execute(
            "UPDATE projects SET total_seconds=?, counter_baseline=? WHERE id=?",
            (
                int(source["total_seconds"]) + int(target["total_seconds"]),
                int(source["counter_baseline"]) + int(target["counter_baseline"]),
                target_id,
            ),
        )
        self._conn.execute(
            "UPDATE sessions SET project_id=? WHERE project_id=?",
            (target_id, source_id),
        )
        source_daily = self._conn.execute(
            "SELECT work_date, day_seconds FROM daily_totals WHERE project_id=?",
            (source_id,),
        ).fetchall()
        for row in source_daily:
            self._conn.execute(
                "INSERT INTO daily_totals "
                "(work_date, project_id, day_seconds) VALUES (?,?,?) "
                "ON CONFLICT(work_date, project_id) DO UPDATE "
                "SET day_seconds=day_seconds + excluded.day_seconds",
                (row["work_date"], target_id, row["day_seconds"]),
            )
        self._conn.execute(
            "DELETE FROM daily_totals WHERE project_id=?", (source_id,)
        )
        self._conn.execute("DELETE FROM projects WHERE id=?", (source_id,))

    def _reconcile_legacy_project_totals(self):
        """Keep old totals without counting sessions from before a reset again."""
        projects = self._conn.execute(
            "SELECT id, total_seconds FROM projects"
        ).fetchall()
        for project in projects:
            sessions = self._conn.execute(
                "SELECT id, duration_seconds FROM sessions "
                "WHERE project_id=? ORDER BY id DESC",
                (project["id"],),
            ).fetchall()
            target = int(project["total_seconds"])
            selected = []
            running = 0
            for session in sessions:
                candidate = running + int(session["duration_seconds"])
                if candidate > target:
                    break
                selected.append(session["id"])
                running = candidate
                if running == target:
                    break

            self._conn.execute(
                "UPDATE sessions SET counts_toward_total=0 WHERE project_id=?",
                (project["id"],),
            )
            if running == target and selected:
                placeholders = ",".join("?" for _ in selected)
                self._conn.execute(
                    f"UPDATE sessions SET counts_toward_total=1 "
                    f"WHERE id IN ({placeholders})",
                    selected,
                )
                baseline = 0
            else:
                baseline = target
            self._conn.execute(
                "UPDATE projects SET counter_baseline=? WHERE id=?",
                (baseline, project["id"]),
            )

    # ── crash recovery ─────────────────────────────────────────────────────────

    def _recover_crashed_sessions(self):
        self._recover_legacy_session()
        rows = {
            row["instance_id"]: row
            for row in self._conn.execute("SELECT * FROM instance_sessions")
        }
        instance_ids = set(rows)
        for name in os.listdir(self._data_dir):
            if name.startswith("instance-") and name.endswith(".lock"):
                instance_ids.add(name[len("instance-") : -len(".lock")])
        instance_ids.discard(self._instance_id)

        for instance_id in sorted(instance_ids):
            lock = FileLock(self._instance_lock_path(instance_id))
            if not lock.acquire():
                continue  # that window is still open
            try:
                if instance_id in rows:
                    self._recover_session(
                        rows[instance_id],
                        "DELETE FROM instance_sessions WHERE instance_id=?",
                        (instance_id,),
                    )
            finally:
                lock.release(remove=True)

    def _recover_legacy_session(self):
        row = self._conn.execute("SELECT * FROM active_session WHERE id=1").fetchone()
        if row is None:
            return
        try:
            age = datetime.now(timezone.utc) - _parse_timestamp(row["last_heartbeat"])
            if timedelta(0) <= age < timedelta(seconds=_LEGACY_ALIVE_SECONDS):
                return  # possibly an older version running in another window
        except (TypeError, ValueError):
            pass  # invalid records are quarantined below
        self._recover_session(
            row,
            "DELETE FROM active_session WHERE id=1",
            (),
            legacy_base=row["base_seconds"],
        )

    def _recover_session(self, row, delete_sql, delete_args, legacy_base=None):
        try:
            hb = _parse_timestamp(row["last_heartbeat"])
            st = _parse_timestamp(row["start_time"])
            elapsed = max(0, int((hb - st).total_seconds()))
            if elapsed == 0 or elapsed < int(row["min_session_seconds"]):
                with self._conn:
                    self._conn.execute(delete_sql, delete_args)
                return

            with self._conn:
                self._ensure_project(row["project_path"], commit=False)
                pid = self._project_id(row["project_path"])
                if legacy_base is None:
                    self._conn.execute(
                        "UPDATE projects SET total_seconds=total_seconds + ? "
                        "WHERE id=?",
                        (elapsed, pid),
                    )
                else:
                    # Older versions could have saved the total before crashing.
                    self._conn.execute(
                        "UPDATE projects SET total_seconds=MAX(total_seconds, ?) "
                        "WHERE id=?",
                        (int(legacy_base) + elapsed, pid),
                    )
                self._conn.execute(
                    "INSERT INTO sessions "
                    "(project_id, start_time, end_time, duration_seconds, recovered) "
                    "VALUES (?,?,?,?,1)",
                    (pid, row["start_time"], row["last_heartbeat"], elapsed),
                )
                self._add_daily_buckets(pid, row["start_time"], elapsed)
                self._conn.execute(delete_sql, delete_args)
        except sqlite3.Error:
            # The record itself may be valid: keep it so the next start retries.
            _LOG.exception("The active session was kept for a later recovery.")
            raise
        except Exception as exc:
            _LOG.exception(
                "Could not recover the active session for %s.", row["project_path"]
            )
            with self._conn:
                self._conn.execute(
                    "INSERT INTO recovery_errors "
                    "(recorded_at, project_path, start_time, last_heartbeat, "
                    "error_message) VALUES (?,?,?,?,?)",
                    (
                        _now(),
                        row["project_path"],
                        row["start_time"],
                        row["last_heartbeat"],
                        f"{type(exc).__name__}: {exc}",
                    ),
                )
                self._conn.execute(delete_sql, delete_args)

    # ── internal helpers ───────────────────────────────────────────────────────

    def _ensure_project(
        self, project_path: str, project_name: str = None, commit: bool = True
    ):
        project_path = normalize_project_path(project_path)
        explicit_name = project_name
        if not project_name:
            project_name = project_name_from_key(project_path)

        self._conn.execute(
            "INSERT OR IGNORE INTO projects "
            "(project_path, project_name, created_at, last_accessed) "
            "VALUES (?,?,?,?)",
            (project_path, project_name, _now(), _now()),
        )
        self._conn.execute(
            "UPDATE projects SET project_name=COALESCE(?, project_name), "
            "last_accessed=? WHERE project_path=?",
            (explicit_name or None, _now(), project_path),
        )
        if commit:
            self._conn.commit()

    def _add_daily_buckets(
        self, project_id: int, start_time_iso: str, duration_seconds: int
    ):
        for work_date, day_seconds in _split_daily_seconds(
            start_time_iso, duration_seconds
        ):
            self._conn.execute(
                "INSERT INTO daily_totals (work_date, project_id, day_seconds) "
                "VALUES (?,?,?) "
                "ON CONFLICT(work_date, project_id) DO UPDATE "
                "SET day_seconds = day_seconds + excluded.day_seconds",
                (work_date, project_id, day_seconds),
            )

    def _project_id(self, project_path: str):
        project_path = normalize_project_path(project_path)
        row = self._conn.execute(
            "SELECT id FROM projects WHERE project_path=?", (project_path,)
        ).fetchone()
        return row["id"] if row else None

    # ── public API – reads ─────────────────────────────────────────────────────

    def get_project_seconds(self, project_path: str) -> int:
        project_path = normalize_project_path(project_path)
        row = self._conn.execute(
            "SELECT total_seconds FROM projects WHERE project_path=?",
            (project_path,),
        ).fetchone()
        return int(row["total_seconds"]) if row else 0

    def get_all_projects(self):
        return self._conn.execute(
            "SELECT p.project_path, p.project_name, p.total_seconds, "
            "p.last_accessed, p.created_at, COUNT(s.id) AS session_count "
            "FROM projects p "
            "LEFT JOIN sessions s ON s.project_id = p.id "
            "GROUP BY p.id "
            "ORDER BY p.last_accessed DESC"
        ).fetchall()

    def get_sessions(self, project_path: str = None):
        if project_path:
            project_path = normalize_project_path(project_path)
            return self._conn.execute(
                "SELECT s.id, s.start_time, s.end_time, s.duration_seconds, "
                "s.recovered, s.counts_toward_total, "
                "p.project_path, p.project_name "
                "FROM sessions s JOIN projects p ON s.project_id=p.id "
                "WHERE p.project_path=? ORDER BY s.start_time DESC",
                (project_path,),
            ).fetchall()
        return self._conn.execute(
            "SELECT s.id, s.start_time, s.end_time, s.duration_seconds, "
            "s.recovered, s.counts_toward_total, p.project_path, p.project_name "
            "FROM sessions s JOIN projects p ON s.project_id=p.id "
            "ORDER BY s.start_time DESC"
        ).fetchall()

    def get_daily_totals(self, days: int = 365):
        """
        Returns daily aggregate seconds for the last `days` calendar days
        across ALL projects.  Used by the heatmap / bar chart.
        """
        since = (date.today() - timedelta(days=days)).isoformat()
        rows = self._conn.execute(
            "SELECT work_date, SUM(day_seconds) AS total_seconds "
            "FROM daily_totals "
            "WHERE work_date >= ? "
            "GROUP BY work_date "
            "ORDER BY work_date ASC",
            (since,),
        ).fetchall()
        return rows

    def get_period_rows(self, start: str, end: str):
        """Daily seconds per project between two ISO dates, both included."""
        return [
            dict(row)
            for row in self._conn.execute(
                "SELECT d.work_date AS date, p.project_name, p.project_path, "
                "d.day_seconds AS seconds "
                "FROM daily_totals d JOIN projects p ON p.id=d.project_id "
                "WHERE d.work_date BETWEEN ? AND ? AND d.day_seconds > 0",
                (start, end),
            )
        ]

    def live_daily_seconds(self, start_time_iso: str, duration_seconds: int):
        """Split a running session into (ISO date, seconds) pairs."""
        return _split_daily_seconds(start_time_iso, duration_seconds)

    def get_weekly_totals(self, weeks: int = 12):
        """
        Returns weekly totals (Mon–Sun) for the last `weeks` weeks.
        Returns list of dicts: {week_start: str, total_seconds: int}.
        """
        weeks = max(1, int(weeks))
        today = date.today()
        current_week = today - timedelta(days=today.weekday())
        since = current_week - timedelta(weeks=weeks - 1)
        rows = self._conn.execute(
            "SELECT work_date, SUM(day_seconds) AS total_seconds "
            "FROM daily_totals WHERE work_date BETWEEN ? AND ? "
            "GROUP BY work_date ORDER BY work_date",
            (since.isoformat(), today.isoformat()),
        ).fetchall()
        buckets: dict = {}
        for row in rows:
            d = date.fromisoformat(row["work_date"])
            week_start = (d - timedelta(days=d.weekday())).isoformat()
            buckets[week_start] = buckets.get(week_start, 0) + row["total_seconds"]
        return [
            {"week_start": k, "total_seconds": v} for k, v in sorted(buckets.items())
        ]

    def get_current_week_seconds(self) -> int:
        """Total recorded since Monday of the current local week."""
        today = date.today()
        week_start = (today - timedelta(days=today.weekday())).isoformat()
        row = self._conn.execute(
            "SELECT COALESCE(SUM(day_seconds),0) AS total "
            "FROM daily_totals WHERE work_date BETWEEN ? AND ?",
            (week_start, today.isoformat()),
        ).fetchone()
        return int(row["total"]) if row else 0

    def get_today_seconds(self) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(SUM(day_seconds),0) AS total "
            "FROM daily_totals WHERE work_date=?",
            (_today(),),
        ).fetchone()
        return int(row["total"]) if row else 0

    def get_streak_days(self) -> int:
        """Number of consecutive days with recorded work ending today or yesterday."""
        rows = self._conn.execute(
            "SELECT DISTINCT work_date FROM daily_totals "
            "WHERE day_seconds > 0 ORDER BY work_date DESC"
        ).fetchall()
        if not rows:
            return 0
        streak = 0
        expected = date.today()
        for row in rows:
            d = date.fromisoformat(row["work_date"])
            if d == expected or (streak == 0 and d == expected - timedelta(days=1)):
                streak += 1
                expected = d - timedelta(days=1)
            else:
                break
        return streak

    def get_recovery_errors(self):
        """Recovery failures preserved for diagnosis and user warnings."""
        return self._conn.execute(
            "SELECT id, recorded_at, project_path, start_time, last_heartbeat, "
            "error_message FROM recovery_errors ORDER BY id DESC"
        ).fetchall()

    def consume_recovery_errors(self):
        """Return warnings not shown yet and mark them as notified."""
        with self._conn:
            rows = self._conn.execute(
                "SELECT id, recorded_at, project_path, start_time, last_heartbeat, "
                "error_message FROM recovery_errors WHERE notified=0 ORDER BY id"
            ).fetchall()
            if rows:
                self._conn.execute(
                    "UPDATE recovery_errors SET notified=1 WHERE notified=0"
                )
        return rows

    # ── public API – writes ────────────────────────────────────────────────────

    def reset_project_seconds(self, project_path: str):
        """Reset the timer and keep its sessions as uncounted history."""
        project_path = normalize_project_path(project_path)
        with self._conn:
            project_id = self._project_id(project_path)
            self._conn.execute(
                "UPDATE projects SET total_seconds=0, counter_baseline=0 "
                "WHERE project_path=?",
                (project_path,),
            )
            if project_id is not None:
                self._conn.execute(
                    "UPDATE sessions SET counts_toward_total=0 WHERE project_id=?",
                    (project_id,),
                )

    def delete_project(self, project_path: str):
        project_path = normalize_project_path(project_path)
        self._conn.execute("DELETE FROM projects WHERE project_path=?", (project_path,))
        self._conn.commit()

    def delete_session(self, session_id: int):
        row = self._conn.execute(
            "SELECT project_id, duration_seconds, start_time "
            "FROM sessions WHERE id=?",
            (session_id,),
        ).fetchone()
        if not row:
            return

        project_id = row["project_id"]
        dur = row["duration_seconds"]
        try:
            buckets = _split_daily_seconds(row["start_time"], dur)
        except ValueError:
            buckets = [(str(row["start_time"])[:10], dur)]

        with self._conn:
            self._conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
            result = self._conn.execute(
                "SELECT p.counter_baseline + COALESCE(SUM(s.duration_seconds), 0) "
                "AS total FROM projects p LEFT JOIN sessions s "
                "ON s.project_id=p.id AND s.counts_toward_total=1 WHERE p.id=?",
                (project_id,),
            ).fetchone()
            self._conn.execute(
                "UPDATE projects SET total_seconds=? WHERE id=?",
                (int(result["total"]), project_id),
            )
            # Use the same local-day split applied when the session was recorded.
            for work_date, day_seconds in buckets:
                self._conn.execute(
                    "UPDATE daily_totals SET day_seconds=MAX(0, day_seconds - ?) "
                    "WHERE work_date=? AND project_id=?",
                    (day_seconds, work_date, project_id),
                )

    def migrate_project_path(self, old_path: str, new_path: str, new_name: str = None):
        old_path = normalize_project_path(old_path)
        new_path = normalize_project_path(new_path)
        if old_path == new_path:
            return

        old_secs = self.get_project_seconds(old_path)
        existing_secs = self.get_project_seconds(new_path)
        merged = old_secs + existing_secs

        with self._conn:
            self._ensure_project(new_path, new_name, commit=False)
            old_id = self._project_id(old_path)
            new_id = self._project_id(new_path)
            old_baseline = 0
            new_baseline = 0
            if old_id:
                old_baseline = self._conn.execute(
                    "SELECT counter_baseline FROM projects WHERE id=?", (old_id,)
                ).fetchone()["counter_baseline"]
            if new_id:
                new_baseline = self._conn.execute(
                    "SELECT counter_baseline FROM projects WHERE id=?", (new_id,)
                ).fetchone()["counter_baseline"]
            self._conn.execute(
                "UPDATE projects SET total_seconds=?, counter_baseline=? "
                "WHERE project_path=?",
                (merged, old_baseline + new_baseline, new_path),
            )
            self._conn.execute(
                "UPDATE instance_sessions SET project_path=? "
                "WHERE instance_id=? AND project_path=?",
                (new_path, self._instance_id, old_path),
            )
            if old_id and new_id:
                self._conn.execute(
                    "UPDATE sessions SET project_id=? WHERE project_id=?",
                    (new_id, old_id),
                )
                old_daily = self._conn.execute(
                    "SELECT work_date, day_seconds FROM daily_totals WHERE project_id=?",
                    (old_id,),
                ).fetchall()
                for row in old_daily:
                    self._conn.execute(
                        "INSERT INTO daily_totals "
                        "(work_date, project_id, day_seconds) VALUES (?,?,?) "
                        "ON CONFLICT(work_date, project_id) DO UPDATE "
                        "SET day_seconds = day_seconds + excluded.day_seconds",
                        (row["work_date"], new_id, row["day_seconds"]),
                    )
                self._conn.execute(
                    "DELETE FROM daily_totals WHERE project_id=?", (old_id,)
                )
                self._conn.execute("DELETE FROM projects WHERE id=?", (old_id,))

    # ── active session (crash guard) ───────────────────────────────────────────

    def begin_active_session(
        self, project_path: str, min_session_seconds: int = 0
    ) -> str:
        now = _now()
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO instance_sessions "
                "(instance_id, project_path, start_time, last_heartbeat, "
                "min_session_seconds) VALUES (?,?,?,?,?)",
                (
                    self._instance_id,
                    normalize_project_path(project_path),
                    now,
                    now,
                    max(0, int(min_session_seconds)),
                ),
            )
        return now

    def update_heartbeat(self):
        with self._conn:
            self._conn.execute(
                "UPDATE instance_sessions SET last_heartbeat=? WHERE instance_id=?",
                (_now(), self._instance_id),
            )

    def end_active_session(
        self,
        project_path: str,
        start_time_iso: str,
        duration_seconds: int,
        project_name: str = None,
    ) -> int:
        """
        Record a finished session, its totals and the cleanup atomically.
        The duration is added to the stored total, which another window may have
        changed meanwhile. Returns the new project total.
        """
        project_path = normalize_project_path(project_path)
        duration_seconds = max(0, int(duration_seconds))
        with self._conn:
            self._ensure_project(project_path, project_name, commit=False)
            pid = self._project_id(project_path)
            if duration_seconds > 0:
                end_time = (
                    _parse_timestamp(start_time_iso)
                    + timedelta(seconds=duration_seconds)
                ).isoformat(timespec="seconds")
                self._conn.execute(
                    "UPDATE projects SET total_seconds=total_seconds + ? WHERE id=?",
                    (duration_seconds, pid),
                )
                self._conn.execute(
                    "INSERT INTO sessions "
                    "(project_id, start_time, end_time, duration_seconds) "
                    "VALUES (?,?,?,?)",
                    (pid, start_time_iso, end_time, duration_seconds),
                )
                self._add_daily_buckets(pid, start_time_iso, duration_seconds)
            self._delete_own_session()
            total = self.get_project_seconds(project_path)
        return total

    def _delete_own_session(self):
        self._conn.execute(
            "DELETE FROM instance_sessions WHERE instance_id=?", (self._instance_id,)
        )

    def is_tracked_elsewhere(self, project_path: str) -> bool:
        """True while another open QGIS window is tracking the project."""
        rows = self._conn.execute(
            "SELECT instance_id FROM instance_sessions "
            "WHERE project_path=? AND instance_id<>?",
            (normalize_project_path(project_path), self._instance_id),
        ).fetchall()
        for row in rows:
            lock = FileLock(self._instance_lock_path(row["instance_id"]))
            if not lock.acquire():
                return True
            lock.release()
        return False

    def live_today_seconds(self, start_time_iso: str, duration_seconds: int) -> int:
        """Part of a running session that belongs to the current local day."""
        return sum(
            seconds
            for work_date, seconds in _split_daily_seconds(
                start_time_iso, duration_seconds
            )
            if work_date == _today()
        )

    def live_current_week_seconds(
        self, start_time_iso: str, duration_seconds: int
    ) -> int:
        """Part of a running session that belongs to the current local week."""
        today = date.today()
        week_start = (today - timedelta(days=today.weekday())).isoformat()
        return sum(
            seconds
            for work_date, seconds in _split_daily_seconds(
                start_time_iso, duration_seconds
            )
            if week_start <= work_date <= today.isoformat()
        )

    def clear_active_session(self):
        with self._conn:
            self._delete_own_session()

    # ── export ─────────────────────────────────────────────────────────────────

    def export_csv(self, path: str):
        projects = self.get_all_projects()
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(
                [
                    "project_name",
                    "project_path",
                    "total_seconds",
                    "total_time_hms",
                    "session_count",
                    "last_accessed",
                    "session_start",
                    "session_end",
                    "session_duration_seconds",
                    "session_recovered",
                    "session_counts_toward_total",
                ]
            )
            for p in projects:
                sessions = self.get_sessions(p["project_path"])
                rows = sessions or [None]
                for session in rows:
                    w.writerow(
                        [
                            p["project_name"],
                            p["project_path"],
                            p["total_seconds"],
                            _fmt(p["total_seconds"]),
                            p["session_count"],
                            p["last_accessed"],
                            session["start_time"] if session else "",
                            session["end_time"] if session else "",
                            session["duration_seconds"] if session else "",
                            bool(session["recovered"]) if session else "",
                            bool(session["counts_toward_total"]) if session else "",
                        ]
                    )

    def export_json(self, path: str):
        projects = self.get_all_projects()
        out = []
        for p in projects:
            sessions = self.get_sessions(p["project_path"])
            out.append(
                {
                    "project_name": p["project_name"],
                    "project_path": p["project_path"],
                    "total_seconds": p["total_seconds"],
                    "total_time_hms": _fmt(p["total_seconds"]),
                    "session_count": p["session_count"],
                    "last_accessed": p["last_accessed"],
                    "sessions": [
                        {
                            "start_time": s["start_time"],
                            "end_time": s["end_time"],
                            "duration_seconds": s["duration_seconds"],
                            "recovered": bool(s["recovered"]),
                            "counts_toward_total": bool(s["counts_toward_total"]),
                        }
                        for s in sessions
                    ],
                }
            )
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)

    # ── lifecycle ──────────────────────────────────────────────────────────────

    def close(self):
        if self._conn:
            self._conn.close()
            self._conn = None
        if self._instance_lock is not None:
            self._instance_lock.release(remove=True)
            self._instance_lock = None
