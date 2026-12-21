"""Household shopping list in users.sqlite3 (schema 4). No model calls.

One list shared by the whole household: any profile can add, check, remove or
clear. An item is "open" while cleared_at IS NULL and "to buy" while checked_at
is also NULL. Clearing soft-deletes the current open batch (cleared_at); removing
a single item deletes that row outright. Either way v1 keeps the schema additive.
"""

import logging
import os
from urllib.parse import urlsplit

try:
    from . import conversation_store, memory_database, mistral_settings, system_health
    from . import persistent_memory as memory
except ImportError:
    import conversation_store
    import memory_database
    import mistral_settings
    import persistent_memory as memory
    import system_health

log = logging.getLogger(__name__)

MAX_ITEMS = 200
MAX_LABEL = 200
MAX_QUANTITY = 60
MAX_NOTE = 300


def _clean(value, limit, *, allow_empty=False):
    if not isinstance(value, str):
        raise memory.MemoryProblem("Article invalide.")
    value = value.strip()
    if not allow_empty and not value:
        raise memory.MemoryProblem("Article invalide.")
    if len(value) > limit or any(ord(c) < 32 and c not in "\n\t" for c in value):
        raise memory.MemoryProblem("Article invalide (trop long ou invalide).")
    return value


def add(store, label, quantity=None, note=None, user_id=None):
    """Add an open item to the shared list; returns the new row id."""
    label = _clean(label, MAX_LABEL)
    quantity = _clean(quantity, MAX_QUANTITY) if quantity else None
    note = _clean(note, MAX_NOTE) if note else None
    with memory_database.connection(store) as db:
        open_count = db.execute(
            "SELECT count(*) FROM shopping_items WHERE cleared_at IS NULL").fetchone()[0]
        if open_count >= MAX_ITEMS:
            raise memory.MemoryProblem("Liste pleine (200 articles maximum).")
        cursor = db.execute(
            """INSERT INTO shopping_items(label,quantity,note,added_by,added_at)
               VALUES(?,?,?,?,?)""",
            (label, quantity, note, user_id, conversation_store.stamp()))
        return cursor.lastrowid


def items(store):
    """Open items: to-buy (unchecked) first, then checked, oldest first."""
    with memory_database.connection(store) as db:
        rows = db.execute(
            """SELECT s.*,a.display_name AS added_name,c.display_name AS checked_name
               FROM shopping_items s
               LEFT JOIN users a ON a.id=s.added_by
               LEFT JOIN users c ON c.id=s.checked_by
               WHERE s.cleared_at IS NULL
               ORDER BY (s.checked_at IS NOT NULL),s.added_at,s.id""").fetchall()
    return [dict(row) for row in rows]


def count_open(store):
    """Number of open items still to buy (unchecked)."""
    with memory_database.connection(store) as db:
        return db.execute(
            "SELECT count(*) FROM shopping_items WHERE cleared_at IS NULL AND checked_at IS NULL"
        ).fetchone()[0]


def _open_item(db, item_id):
    row = db.execute(
        "SELECT id,checked_at FROM shopping_items WHERE id=? AND cleared_at IS NULL",
        (item_id,)).fetchone()
    if row is None:
        raise memory.MemoryProblem("Article introuvable.")
    return row


def toggle(store, item_id, user_id):
    """Check an open item (or uncheck a checked one); returns the new state."""
    with memory_database.connection(store) as db:
        row = _open_item(db, item_id)
        if row["checked_at"] is None:
            db.execute(
                "UPDATE shopping_items SET checked_by=?,checked_at=? WHERE id=?",
                (user_id, conversation_store.stamp(), item_id))
            return True
        db.execute(
            "UPDATE shopping_items SET checked_by=NULL,checked_at=NULL WHERE id=?",
            (item_id,))
        return False


def remove(store, item_id):
    """Delete one open item's row outright (deliberate single-item action)."""
    with memory_database.connection(store) as db:
        _open_item(db, item_id)
        db.execute("DELETE FROM shopping_items WHERE id=?", (item_id,))


def clear(store, user_id):
    """Soft-delete the current open batch (cleared_at); returns the count."""
    with memory_database.connection(store) as db:
        cursor = db.execute(
            "UPDATE shopping_items SET cleared_at=? WHERE cleared_at IS NULL",
            (conversation_store.stamp(),))
        count = cursor.rowcount
    if count:
        log.info("shopping status=cleared items=%d by=%s", count, user_id)
    return count


def _valid_url(url):
    """Shape check mirroring terminal_qr.make: plain http(s) host, no credentials."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return False
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        return False
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                 and not parsed.username and not parsed.password)
        _ = parsed.port  # Reject malformed ports too, without connecting anywhere.
    except ValueError:
        valid = False
    return bool(valid)


def courses_url(env=None):
    """Tailnet URL of the /courses web mirror, or None when it cannot be built.

    MINITEL_COURSES_URL (machine-local .env) overrides everything with the exact
    URL to encode. Otherwise the address is derived from the read-only
    `tailscale status` probe: MagicDNS name when present, else the first tailnet
    IP, on the admin interface port. Nothing is fetched and no listener changes;
    the page already exists on the tailnet.
    """
    env = os.environ if env is None else env
    configured = env.get("MINITEL_COURSES_URL", "").strip()
    if configured:
        return configured if _valid_url(configured) else None
    host = system_health.tailscale_host()
    if not host:
        return None
    candidate = f"http://{host}:{mistral_settings.ADMIN_PORT}/courses"
    return candidate if _valid_url(candidate) else None
