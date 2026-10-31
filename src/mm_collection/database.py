"""SQLite connection and migration helpers."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path

DATABASE_FILENAME = "collection.sqlite"

Migration = tuple[int, str, Callable[[sqlite3.Connection], None]]


def data_directory() -> Path:
    """Return the configured runtime data directory."""
    configured = os.environ.get("MM_COLLECTION_DATA_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "data"


def database_path() -> Path:
    return data_directory() / DATABASE_FILENAME


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open a database connection with referential integrity enabled."""
    target = path or database_path()
    connection = sqlite3.connect(target)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _initial_schema(connection: sqlite3.Connection) -> None:
    statements = (
        """
        CREATE TABLE items (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL CHECK (length(trim(title)) > 0),
            date_added TEXT NOT NULL DEFAULT (
                strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
            ),
            author TEXT,
            date_created TEXT,
            type TEXT,
            date_acquired TEXT,
            seller TEXT,
            price TEXT,
            story TEXT
        )
        """,
        """
        CREATE TABLE photos (
            id INTEGER PRIMARY KEY,
            item_id INTEGER NOT NULL,
            original_path TEXT NOT NULL CHECK (length(trim(original_path)) > 0),
            display_path TEXT NOT NULL CHECK (length(trim(display_path)) > 0),
            position INTEGER NOT NULL DEFAULT 0 CHECK (position >= 0),
            is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
            caption TEXT,
            FOREIGN KEY (item_id) REFERENCES items(id) ON DELETE CASCADE
        )
        """,
        """
        CREATE INDEX photos_item_position_idx
        ON photos(item_id, position, id)
        """,
        """
        CREATE UNIQUE INDEX photos_one_primary_per_item_idx
        ON photos(item_id)
        WHERE is_primary = 1
        """,
    )
    for statement in statements:
        connection.execute(statement)


def _add_location_and_origin(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE items ADD COLUMN location TEXT")
    connection.execute("ALTER TABLE items ADD COLUMN origin TEXT")


def _rename_item_dates(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE items RENAME COLUMN date_created TO made")
    connection.execute("ALTER TABLE items RENAME COLUMN date_acquired TO acquired")


def _rename_acquired_on(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE items RENAME COLUMN acquired TO acquired_on")


def _rename_acquired(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE items RENAME COLUMN acquired_on TO acquired")


def _rename_added(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE items RENAME COLUMN date_added TO added")


def _add_background(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE items ADD COLUMN background TEXT")


def _drop_photo_captions(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE photos DROP COLUMN caption")


MIGRATIONS: tuple[Migration, ...] = (
    (1, "initial_schema", _initial_schema),
    (2, "add_location_and_origin", _add_location_and_origin),
    (3, "rename_item_dates", _rename_item_dates),
    (4, "rename_acquired_on", _rename_acquired_on),
    (5, "rename_acquired", _rename_acquired),
    (6, "rename_added", _rename_added),
    (7, "add_background", _add_background),
    (8, "drop_photo_captions", _drop_photo_captions),
)


def apply_migrations(path: Path | None = None) -> None:
    """Create the database and atomically apply each pending migration once."""
    target = path or database_path()
    target.parent.mkdir(parents=True, exist_ok=True)

    with connect(target) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL DEFAULT (
                    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                )
            )
            """
        )
        applied = {
            row["version"]
            for row in connection.execute("SELECT version FROM schema_migrations")
        }
        connection.execute("BEGIN")
        for version, name, migration in MIGRATIONS:
            if version in applied:
                continue
            migration(connection)
            connection.execute(
                "INSERT INTO schema_migrations(version, name) VALUES (?, ?)",
                (version, name),
            )


def list_items(
    path: Path | None = None,
    query: str | None = None,
    item_type: str | None = None,
    location: str | None = None,
    acquired_year: str | None = None,
) -> list[dict[str, object]]:
    """Return matching items by acquired date, falling back to added, newest first."""
    search = (query or "").strip()
    conditions: list[str] = []
    parameters: list[str] = []
    if search:
        escaped = (
            search.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        pattern = f"%{escaped}%"
        conditions.append(
            """(
                items.title LIKE ? ESCAPE '\\'
                OR COALESCE(items.author, '') LIKE ? ESCAPE '\\'
                OR COALESCE(items.type, '') LIKE ? ESCAPE '\\'
                OR COALESCE(items.made, '') LIKE ? ESCAPE '\\'
                OR COALESCE(items.acquired, '') LIKE ? ESCAPE '\\'
                OR COALESCE(items.seller, '') LIKE ? ESCAPE '\\'
                OR COALESCE(items.location, '') LIKE ? ESCAPE '\\'
                OR COALESCE(items.origin, '') LIKE ? ESCAPE '\\'
                OR COALESCE(items.story, '') LIKE ? ESCAPE '\\'
                OR COALESCE(items.background, '') LIKE ? ESCAPE '\\'
            )"""
        )
        parameters.extend([pattern] * 10)

    for condition, value in (
        ("items.type = ?", item_type),
        ("items.location = ?", location),
        ("substr(items.acquired, 1, 4) = ?", acquired_year),
    ):
        if value:
            conditions.append(condition)
            parameters.append(value)

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    with connect(path) as connection:
        rows = connection.execute(
            f"""
            SELECT items.*, photos.display_path AS primary_photo
            FROM items
            LEFT JOIN photos
                ON photos.item_id = items.id
                AND photos.is_primary = 1
            {where}
            ORDER BY
                COALESCE(NULLIF(items.acquired, ''), substr(items.added, 1, 10)) DESC,
                items.added DESC,
                items.id DESC
            """,
            parameters,
        ).fetchall()
    return [dict(row) for row in rows]


def list_filter_options(path: Path | None = None) -> dict[str, list[str]]:
    """Return the distinct values in use for each collection filter."""
    with connect(path) as connection:
        row = connection.execute(
            """
            SELECT
                json_group_array(DISTINCT NULLIF(type, '')) AS type,
                json_group_array(DISTINCT NULLIF(location, '')) AS location,
                json_group_array(DISTINCT NULLIF(substr(acquired, 1, 4), ''))
                    AS acquired
            FROM items
            """
        ).fetchone()
    values = {
        name: [value for value in json.loads(row[name]) if value]
        for name in ("type", "location", "acquired")
    }
    return {
        "type": values["type"],
        "location": sorted(values["location"], key=str.casefold),
        "acquired": sorted(values["acquired"], reverse=True),
    }


def get_item(item_id: int, path: Path | None = None) -> dict[str, object] | None:
    """Return one item with its ordered photographs, or None when absent."""
    with connect(path) as connection:
        item_row = connection.execute(
            "SELECT * FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        if item_row is None:
            return None
        photo_rows = connection.execute(
            """
            SELECT * FROM photos
            WHERE item_id = ?
            ORDER BY is_primary DESC, position, id
            """,
            (item_id,),
        ).fetchall()

    item = dict(item_row)
    photos = [dict(row) for row in photo_rows]
    primary = next((photo for photo in photos if photo["is_primary"]), None)
    item["photos"] = photos
    item["primary_photo"] = primary
    item["additional_photos"] = [
        photo for photo in photos if primary is None or photo["id"] != primary["id"]
    ]
    return item


def update_item(
    item_id: int,
    values: dict[str, str | None],
    path: Path | None = None,
) -> bool:
    """Update editable metadata without changing the creation timestamp."""
    with connect(path) as connection:
        result = connection.execute(
            """
            UPDATE items SET
                title = ?,
                author = ?,
                made = ?,
                type = ?,
                origin = ?,
                acquired = ?,
                seller = ?,
                price = ?,
                location = ?,
                story = ?,
                background = ?
            WHERE id = ?
            """,
            (
                values.get("title"),
                values.get("author"),
                values.get("made"),
                values.get("type"),
                values.get("origin"),
                values.get("acquired"),
                values.get("seller"),
                values.get("price"),
                values.get("location"),
                values.get("story"),
                values.get("background"),
                item_id,
            ),
        )
    return result.rowcount == 1
