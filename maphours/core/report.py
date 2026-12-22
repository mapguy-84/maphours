"""Period report: grouping of daily totals and CSV output."""

import csv

GROUPINGS = ("project", "day", "day_project")

_COLUMNS = {
    "project": ("project_name", "project_path"),
    "day": ("date",),
    "day_project": ("date", "project_name", "project_path"),
}


def format_hms(seconds: int) -> str:
    hours, rest = divmod(int(seconds), 3600)
    return f"{hours:02d}:{rest // 60:02d}:{rest % 60:02d}"


def group_rows(rows, grouping: str):
    """
    Sum daily rows ({date, project_name, project_path, seconds}).
    Days are sorted chronologically; projects by descending time.
    """
    if grouping not in GROUPINGS:
        raise ValueError(f"Unknown grouping: {grouping}")
    groups = {}
    for row in rows:
        key = (
            row["date"] if "day" in grouping else "",
            row["project_path"] if "project" in grouping else "",
        )
        if key not in groups:
            groups[key] = {
                "date": key[0],
                "project_name": row["project_name"] if key[1] else "",
                "project_path": key[1],
                "seconds": 0,
            }
        groups[key]["seconds"] += int(row["seconds"])
    result = [group for group in groups.values() if group["seconds"] > 0]
    return sorted(result, key=lambda g: (g["date"], -g["seconds"], g["project_name"]))


def write_report_csv(path: str, groups, grouping: str):
    columns = _COLUMNS[grouping]
    with open(path, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow([*columns, "seconds", "time_hms", "hours"])
        for group in groups:
            seconds = group["seconds"]
            writer.writerow(
                [group[column] for column in columns]
                + [seconds, format_hms(seconds), f"{seconds / 3600:.2f}"]
            )
