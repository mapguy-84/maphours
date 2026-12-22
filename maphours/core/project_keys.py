"""Stable keys for projects stored in files, GeoPackages and databases."""

import ntpath
import os
import re
from urllib.parse import parse_qsl, quote, unquote

UNSAVED_PREFIX = "__unsaved__"
# Two or more letters before the colon, so Windows drives do not match.
_STORAGE_URI = re.compile(r"^[a-z][a-z0-9+.\-]+:", re.IGNORECASE)
# Everything else in the query, credentials included, is dropped.
_QUERY_KEYS = ("dbname", "project", "projectname", "schema", "service")


def is_storage_uri(value: str) -> bool:
    """True for projects kept in a GeoPackage, PostgreSQL or Oracle database."""
    return bool(
        value
        and not value.startswith(UNSAVED_PREFIX)
        and _STORAGE_URI.match(value)
    )


def _normalize_file_path(path: str) -> str:
    drive, _ = ntpath.splitdrive(path)
    if os.name == "nt" or drive or path.startswith("\\\\"):
        return ntpath.normcase(ntpath.normpath(path))
    return os.path.realpath(os.path.abspath(os.path.normpath(path)))


def _split_storage_uri(uri: str):
    scheme, _, rest = uri.partition(":")
    location, _, query = rest.partition("?")
    query = query.partition("#")[0].replace("+", "%2B")
    values = {
        key.lower(): value
        for key, value in parse_qsl(query, keep_blank_values=True)
        if key.lower() in _QUERY_KEYS
    }
    return scheme.lower(), location, values


def _normalize_storage_uri(uri: str) -> str:
    scheme, location, values = _split_storage_uri(uri)
    if location.startswith("//"):
        # Keep host and port only: user and password are never stored.
        location = "//" + location[2:].partition("/")[0].rpartition("@")[2].lower()
    else:
        path = unquote(location)
        if re.match(r"^/[A-Za-z]:", path):
            path = path[1:]
        location = quote(_normalize_file_path(path), safe="/:\\")
    query = "&".join(f"{k}={quote(v, safe='')}" for k, v in sorted(values.items()))
    return f"{scheme}:{location}" + (f"?{query}" if query else "")


def normalize_project_path(project_path: str) -> str:
    """Return the same key for equivalent locations of one project."""
    if not project_path or project_path.startswith(UNSAVED_PREFIX):
        return project_path
    if is_storage_uri(project_path):
        return _normalize_storage_uri(project_path)
    return _normalize_file_path(project_path)


def project_name_from_key(key: str) -> str:
    """Fallback name for a project without a title."""
    if key.startswith(UNSAVED_PREFIX):
        return "Unsaved project"
    if is_storage_uri(key):
        scheme, _, values = _split_storage_uri(key)
        return values.get("projectname") or values.get("project") or scheme
    return os.path.splitext(os.path.basename(key))[0] or key
