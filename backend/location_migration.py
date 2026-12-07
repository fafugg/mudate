"""One-time user-requested location backfill, with a pre-migration backup."""

import logging
import os
import shutil
from datetime import datetime, timezone

from storage import DB_PATH, atomic_update, read_db

logger = logging.getLogger(__name__)
_MIGRATION = "location_scope_buenos_aires_v1"


def needs_location_backfill(db: dict) -> bool:
    return not db.get("_migrations", {}).get(_MIGRATION)


def apply_location_backfill(db: dict) -> bool:
    if not needs_location_backfill(db):
        return False
    facu = db.get("users", {}).get("facu")
    if facu is not None:
        facu["country"] = "Argentina"
        for session in facu.get("sessions", {}).values():
            session["province"] = "Buenos Aires"
    for house in db.get("houses", {}).values():
        house["province"] = "Buenos Aires"
    db.setdefault("_migrations", {})[_MIGRATION] = datetime.now(timezone.utc).isoformat()
    return True


def migrate_location_fields() -> bool:
    if not needs_location_backfill(read_db()):
        return False
    changed = False

    def update(db):
        nonlocal changed
        if not needs_location_backfill(db):
            return
        # atomic_update holds the DB file lock here, so the backup and update
        # refer to the same snapshot. Never overwrite an earlier backup.
        backup = None
        if os.path.exists(DB_PATH):
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup = f"{DB_PATH}.before-location-backfill-{stamp}.json"
            with open(DB_PATH, "rb") as source, open(backup, "xb") as destination:
                shutil.copyfileobj(source, destination)
        changed = apply_location_backfill(db)
        if backup:
            logger.info("Location backfill backup: %s", backup)

    atomic_update(update)
    return changed
