# MapHours

MapHours is a time tracking plugin for QGIS. It tracks time per project with automatic persistence, crash recovery, session history, and exports.

The plugin adds a small toolbar to QGIS so you can start, pause, stop, inspect statistics, and configure tracking without leaving the main window.

![Plugin toolbar](assets/plugin_gui.png)

## What is implemented

- Per-project time tracking with independent totals for each `.qgs` or `.qgz` project,
  and for projects stored in GeoPackage, PostgreSQL or Oracle
- Safe use of several QGIS windows with the same profile
- Start, pause, resume, and stop controls in a dedicated toolbar
- Automatic persistence in SQLite
- Transactional SQLite migrations with versioned backups
- Crash recovery based on heartbeat checkpoints, including quarantine of
  malformed recovery records
- Tracking for unsaved projects, with migration to the real file path after the first save
- Independent history after `Save As`
- Optional auto-start when a project is opened
- Optional auto-pause after inactivity, with a resume button or automatic resume
- Report by period, project and day, with CSV export
- Optional auto-pause when QGIS loses focus or is minimized
- Minimum session duration enforced during normal use and crash recovery
- Sessions spanning midnight split across local calendar days
- Session history with recovered-session flag
- Summary statistics with KPIs, recent sessions, and activity heatmap
- Project management actions: copy time, reset total, delete project record
- Session management: delete individual sessions and recalculate totals
- Project summaries and detailed sessions in CSV and JSON exports
- Optional toolbar project name
- Optional daily goal and toolbar progress bar
- English and Portuguese interface, with English as the default
- Accessible textual state for running and paused sessions
- Keyboard shortcut: `Ctrl+Alt+T` to start/pause/resume

## Upgrading from Time Tracker

MapHours was called Time Tracker up to version 0.4, and version 0.5.0 still used the
old folder name, `qgis_time_tracker`.

1. In the plugin manager, uninstall the previous version.
2. Install MapHours and restart QGIS.

On the first start, MapHours copies the existing history to its own database and
keeps your settings. The previous database is not changed. Do not keep both versions
enabled: each one would track time in its own database.

## Compatibility

The plugin declares support for QGIS 3.22 to 4.x (Qt 5 and Qt 6). The automated
tests pass on:

| QGIS | Qt | System |
|---|---|---|
| 3.40 | 5 | Linux |
| 3.44 | 5 | Windows |
| 4.2 | 6 | Windows |

Other versions and macOS have not been tested. The plugin is marked as
experimental, so enable `Show also experimental plugins` in the plugin manager
settings if it is not listed.

## Privacy

All tracked data is stored locally in the user's QGIS profile directory.

The plugin does not transmit, collect, upload, or share any tracking information with external services.

CSV and JSON exports include project names and full file paths. Review them before
sharing.

For projects stored in a database, only the server, database, schema and project
name are saved. User names and passwords are never stored.

## Known limitations

- Each QGIS window tracks its own time. If two windows are tracking at once, both
  periods are added to the totals.
- All open windows should run the same version of MapHours.
- Projects in GeoPackage are covered by the automated tests. PostgreSQL and Oracle
  projects are supported but have not been tested against a real server.
- With the idle timeout disabled, time while the computer sleeps may be counted.

## Installation

### Install from ZIP

1. Create a ZIP containing the `maphours/` folder.
2. In QGIS, open `Plugins > Manage and Install Plugins > Install from ZIP`.
3. Select the ZIP file.
4. Install and enable the plugin.

### Manual install

Copy `maphours/` into your QGIS plugins directory:

| OS | Default path |
|---|---|
| Linux | `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/` |
| macOS | `~/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins/` |
| Windows | `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\` |

For QGIS 4, replace `QGIS3` with `QGIS4`. If you use another profile, replace
`default` with its name.

Then restart QGIS and enable the plugin in `Plugins > Manage and Install Plugins`.

## Toolbar workflow

The toolbar provides:

- `▶` start or resume tracking
- `⏸` pause tracking
- `⏹` stop tracking
- `📊` open statistics
- `⚙` open settings

The timer label supports a context menu to copy the current time and access quick start/pause/stop actions.

If enabled in settings, the toolbar can also show:

- the current project name
- a daily progress bar under the timer

## Settings

The settings dialog currently supports:

- idle timeout in minutes, including disabled mode
- pause on focus loss or minimize
- automatic resume when activity returns after inactivity
- auto-start when opening a project
- minimum session duration setting
- notification when a session ends
- daily work goal in hours
- show daily progress bar in toolbar
- confirm-before-reset preference
- show project name in toolbar
- interface language (`English` or `Português`), with English selected by default;
  dates follow the selected language

![Settings dialog](assets/plugin_settings.png)

## Statistics and data management

The statistics dialog has four tabs:

![Statistics summary](assets/plugin_statistics.png)

### Summary

- Today, This Week, All Time, Day Streak, and Projects KPIs
- activity heatmap for the last 12 weeks
- recent sessions list

### Projects

- filter by project name or path
- inspect total time, session count, and last access
- copy tracked time to the clipboard
- reset a project's total time
- delete a project's record and all of its sessions

### Session History

- browse recorded sessions across projects
- see recovered sessions flagged in the table
- delete individual sessions

### Report

- choose this week, this month, last month, this year or custom dates
- filter by project and group by project, by day, or by day and project
- see totals in hours and minutes and in decimal hours
- export the displayed rows to CSV

![Period report](assets/plugin_report.png)

The report uses daily totals, so it includes time from before a timer reset and
splits sessions that cross midnight.

The dialog also supports exporting tracked data to CSV or JSON. Live sessions
are included in the summary indicators, which continue updating while the
statistics window is open.

## Data storage

All data is stored in a SQLite database under the QGIS profile directory:

```text
{QGIS profile dir}/maphours/maphours.db
```

The database schema includes:

- `projects`: cumulative total per project
- `sessions`: individual tracked sessions
- `instance_sessions`: the running session of each open QGIS window, used for crash
  recovery
- `active_session`: running session of versions up to 0.4, kept for compatibility
- `daily_totals`: aggregated daily totals used by the summary views
- `recovery_errors`: malformed active sessions preserved for diagnosis

SQLite is opened with:

- `WAL` journal mode
- foreign keys enabled
- `synchronous=NORMAL`

## Crash recovery behavior

- While tracking is running, the plugin updates a heartbeat every 5 seconds.
- If QGIS crashes, the plugin recovers the last active session from the saved heartbeat on the next startup.
- The configured minimum duration is also enforced during recovery.
- Recovered sessions are marked in session history and in the recent sessions summary.
- Invalid recovery records are preserved for diagnosis and reported in QGIS
  without preventing a new session from starting.

In practice, this means a crash should lose at most about 5 seconds of tracked time.

## Unsaved projects

Each unsaved project is tracked under a distinct internal `__unsaved__` key.

When the project is saved for the first time, the plugin migrates accumulated totals and session history to the real project path so the tracked data is preserved.

When an already-saved project is saved under a different path, its existing
history remains with the original file and the new file starts an independent
tracking record.

## Export formats

### CSV

Exports one row per session, repeating the project fields. Projects without
sessions have a single row with empty session columns:

- `project_name`
- `project_path`
- `total_seconds`
- `total_time_hms`
- `session_count`
- `last_accessed`
- `session_start`
- `session_end`
- `session_duration_seconds`
- `session_recovered`
- `session_counts_toward_total`

### JSON

Exports the same project-level fields plus nested session history for each project:

- `start_time`
- `end_time`
- `duration_seconds`
- `recovered`
- `counts_toward_total`

## Database upgrades

Existing databases are upgraded automatically. Before changing an older schema,
the plugin creates a backup beside the database using the name
`maphours.db.bak-v<version>`. Project paths are normalized during migration
so equivalent paths do not create duplicate records, including case and
separator differences on Windows.

## Development and tests

Run the headless test suite with the Python environment that exposes the QGIS
bindings:

```bash
python -m pytest
```

The development tools can be installed with `pip install -r requirements-dev.txt`.
To check the code style, run:

```bash
ruff check .
```

## License

See [maphours/LICENSE](maphours/LICENSE).
