# Changelog

## 0.6.0

- The plugin folder, database and settings now use the MapHours name.
- Existing history and settings are imported on the first start. The previous
  database is kept unchanged.

## 0.5.0

- Renamed the plugin to MapHours. The folder, database and settings are kept.
- Added a choice between English and Portuguese in the settings, with English as
  the default language.
- Added a report by period, project and day, with CSV export.
- Several QGIS windows using the same profile no longer duplicate sessions.
- Projects stored in GeoPackage, PostgreSQL and Oracle have their own history.
  User names and passwords are never stored.
- After an idle pause, a message offers to resume tracking. Resuming can also be
  automatic.
- With the idle timeout enabled, computer sleep no longer counts as working time
  beyond that timeout.
- Saving a project while tracking no longer discards short sessions.
- The history of a new project is moved only after its file has been written.
- Deleting a session of the current project no longer brings its time back, and
  the correct local days are now adjusted.
- Finished sessions and all migrations are now either saved completely or rolled
  back.
- A database error during recovery keeps the session for another attempt.
- Splitting sessions by day respects the daylight-saving offset of their date.
- Project titles are no longer replaced by the file name.
- Opening projects with automatic start no longer creates empty records.
- Fixed the activity map after a refresh and HTML markup shown in confirmations.
- The activity map uses a blue scale that colour-blind users can read.
- Session lists show the newest sessions first.
- Dates follow the selected language, using the ISO format in English.
- The minimum declared QGIS version is now 3.22.
- Added automated tests on GitHub for QGIS 3.22, 3.44 and 4.4.

## 0.4.0

- Minimum durations are also enforced during crash recovery.
- Sessions that cross midnight are split by local day.
- SQLite migrations are transactional and create a versioned backup before
  changing existing databases.
- Invalid recovery records are preserved for diagnosis and reported without
  preventing new sessions.
- Resetting the timer keeps the history without counting it in the new total.
- Fixed the current week total, resuming after inactivity, unsaved projects and
  the behaviour of `Save As`.
- Equivalent paths are merged, including case and separator differences on
  Windows.
- Indicators include the active session and update live.
- The CSV export includes the details of each session.
- Fixed the numeric sorting of times and dates and the accuracy of the idle
  timeout.
- Translated the interface into Portuguese and added accessible text for the
  running and paused states.
- Unloading the plugin removes its toolbar, widgets, filters and shortcuts.
- Added an automated test suite for persistence, tracking, migrations and UI.
