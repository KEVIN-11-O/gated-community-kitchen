"""One-time migration: add the Home Chefs Antony and Safreen and split the 27 menu dishes between three chefs.

Run it with the app stopped:

    .venv\\Scripts\\python.exe migrate_chefs.py

It works on whatever database the app uses (MongoDB, or local_fallback_db.json) and is safe to run again.
Only the two chef accounts and the owner fields of dishes 101-127 are written: never orders, customers or stock.
"""

import json
import os
import shutil
import sys
import urllib.request
from datetime import datetime
from typing import Any, Dict, Optional

from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

from db import DatabaseManager, LocalDatabase, get_db_manager  # noqa: E402  (needs .env loaded first)

FALLBACK_PATH = os.path.join(BASE_DIR, "local_fallback_db.json")
NEW_CHEF_EMAILS = ("antony.chef@emeraldheights.in", "safreen.chef@emeraldheights.in")


def seed_data() -> LocalDatabase:
    """The accounts and menu a fresh install gets, built in memory, so db.py stays the only place that defines them."""
    seeder = DatabaseManager.__new__(DatabaseManager)  # skip __init__: no connection and no file
    seeder.db = LocalDatabase()
    seeder._seed_users_and_profiles()
    seeder._seed_curated_customer_menu()
    return seeder.db


def app_is_running() -> bool:
    url = f"http://127.0.0.1:{os.getenv('PORT', '5000')}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            return json.load(resp).get("service") == "Gated Community Kitchen"
    except (OSError, ValueError, AttributeError):
        return False


def backup_fallback_file() -> Optional[str]:
    if not os.path.exists(FALLBACK_PATH):
        return None
    target = os.path.join(BASE_DIR, f"local_fallback_db.backup-{datetime.now():%Y%m%d-%H%M%S-%f}.json")
    shutil.copy2(FALLBACK_PATH, target)
    return target


def find_conflict(db: Any, seed: LocalDatabase) -> Optional[str]:
    """A different account already using a new chef's email, username or kitchen name."""
    for email in NEW_CHEF_EMAILS:
        new = seed["users"].find_one({"email": email})
        for user in db["users"].find({}):
            if user.get("email") == email:
                if user.get("role") != "chef":
                    return f"{email} is already registered as a {user.get('role')}."
            elif str(user.get("username") or "").lower() == new["username"]:
                return f"Username '{new['username']}' is already used by another account."
            elif str(user.get("kitchen_name") or "").strip().lower() == new["kitchen_name"].lower():
                return f"Kitchen name \"{new['kitchen_name']}\" is already used by another account."
    return None


def migrate(db: Any, seed: LocalDatabase) -> Dict[str, int]:
    counts = {"users added": 0, "chefs added": 0, "food_items updated": 0, "food_inventory updated": 0}
    for name in ("users", "chefs"):
        for email in NEW_CHEF_EMAILS:
            if not db[name].find_one({"email": email}):
                doc = seed[name].find_one({"email": email})
                doc.pop("_id", None)  # let the target database create its own id
                db[name].insert_one(doc)
                counts[f"{name} added"] += 1

    def set_owner(name: str, key: Dict[str, Any], owner: Dict[str, Any]) -> None:
        doc = db[name].find_one(key)
        if doc and any(doc.get(field) != value for field, value in owner.items()):
            db[name].update_one(key, {"$set": owner})
            counts[f"{name} updated"] += 1

    for dish in seed["food_items"].find({}):
        # The chef may have renamed the kitchen or moved flat since: use the live profile.
        profile = db["chefs"].find_one({"email": dish["chef_email"]}) or {}
        kitchen = profile.get("kitchen_name") or dish["chef"]
        flat = profile.get("flat_no") or dish["flat"]
        set_owner("food_items", {"id": dish["id"]}, {"chef": kitchen, "chef_email": dish["chef_email"], "flat": flat})
        set_owner("food_inventory", {"dish_id": dish["id"]}, {"chef": kitchen})
    return counts


def main() -> int:
    if app_is_running():
        print("The app is running. Stop it first: it could overwrite the migrated data. Nothing was changed.")
        return 1
    backup = backup_fallback_file()  # before the db manager opens the file
    print(f"Backup: {backup or 'not needed (no local_fallback_db.json)'}")

    dbm = get_db_manager()
    status = dbm.get_status()
    print(f"Database: {status['url'] + ' / ' + status['db_name'] if dbm.connected else status['fallback_target']}")
    if not dbm.connected and os.getenv("MONGO_URI", "").strip():
        print("Note: MONGO_URI is set but MongoDB is not reachable, so only the local fallback is migrated.")

    seed = seed_data()
    conflict = find_conflict(dbm.db, seed)
    if conflict:
        print(f"Stopped, nothing was changed: {conflict}")
        return 1
    for label, count in migrate(dbm.db, seed).items():
        print(f"{label}: {count}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
