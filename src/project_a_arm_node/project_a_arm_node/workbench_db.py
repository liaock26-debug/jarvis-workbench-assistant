"""Shared SQLite schema and seed for Project A workbench fixtures and Inventory."""

from project_a_arm_node.protocol import DEFAULT_INVENTORY, DEFAULT_USERS, LOCATION_ROWS, STORAGE_ZONES


STORAGE_ZONE_COLUMN = "TEXT CHECK(storage_zone IN (" + ", ".join(repr(zone) for zone in STORAGE_ZONES) + "))"


def create_tables(db):
    db.execute(f"""CREATE TABLE IF NOT EXISTS users (
        user_id TEXT PRIMARY KEY, name TEXT NOT NULL, storage_zone {STORAGE_ZONE_COLUMN}
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS locations (
        location TEXT PRIMARY KEY, zone TEXT NOT NULL, capacity INTEGER
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS objects (
        object_id TEXT PRIMARY KEY, name TEXT NOT NULL,
        owner TEXT NOT NULL REFERENCES users(user_id), location TEXT NOT NULL,
        home_location TEXT REFERENCES locations(location)
    )""")
    create_vision_table(db)


# Vision hints for objects registered from a desk photo (additive side table; the objects table and
# its seed stay unchanged, so older databases and the demo reset keep working).
VISION_COLUMNS = ("object_id", "name_en", "color", "xy_mm", "yaw_deg", "width_mm", "graspable",
                  "center_px", "size_px", "confidence", "seen_at", "registered_by")
# Added 2026-12-19 night: the local appearance signature (identity after registration) and the long side.
VISION_EXTRA_COLUMNS = (("signature", "TEXT"), ("length_mm", "REAL"))


def create_vision_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS object_vision (
        object_id TEXT PRIMARY KEY, name_en TEXT, color TEXT, xy_mm TEXT, yaw_deg REAL, width_mm REAL,
        graspable INTEGER, center_px TEXT, size_px TEXT, confidence REAL, seen_at REAL, registered_by TEXT
    )""")
    present = {row[1] for row in db.execute("PRAGMA table_info(object_vision)")}
    for column, kind in VISION_EXTRA_COLUMNS:
        if column not in present:
            db.execute(f"ALTER TABLE object_vision ADD COLUMN {column} {kind}")


def ensure_locations(db):
    db.executemany(
        """INSERT INTO locations(location, zone, capacity) VALUES (?, ?, ?)
           ON CONFLICT(location) DO UPDATE SET zone=excluded.zone, capacity=excluded.capacity
           WHERE zone IS NOT excluded.zone OR capacity IS NOT excluded.capacity""",
        LOCATION_ROWS,
    )


def seed_objects(db):
    db.executemany(
        "INSERT INTO objects(object_id, name, owner, location, home_location) VALUES (?, ?, ?, ?, ?)",
        [(*record, record[-1]) for record in DEFAULT_INVENTORY],
    )


def seed_workbench(db):
    db.executemany("INSERT INTO users(user_id, name, storage_zone) VALUES (?, ?, ?)", DEFAULT_USERS)
    seed_objects(db)
