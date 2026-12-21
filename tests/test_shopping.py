"""Household shopping list: data semantics, console dispatch and the /courses
web checklist (optional PIN, CSRF, no admin login). Real temporary SQLite, no
network."""

from unittest.mock import Mock

import pytest

from services import admin_ui as admin
from services import memory_session as sessions
from services import persistent_memory as memory
from services import recipe_console, shopping


@pytest.fixture
def people():
    made = []

    def make(name):
        subject = sessions.MemorySession(name, model=Mock())
        subject.embeddings = Mock()
        subject.embeddings.embed.return_value = [[1.0] + [0.0] * 1023] * 8
        made.append(subject)
        return subject

    yield make
    for subject in made:
        subject.close()


def console_for(subject):
    console = recipe_console.Session(subject, Mock())
    subject.recipes = console
    return console


# ── data semantics ───────────────────────────────────────────────────
def test_add_list_toggle_remove_and_soft_clear_batch(people):
    alice, bob = people("Alice"), people("Bob")
    first = shopping.add(alice.store, "lait", "1L", None, alice.user.id)
    shopping.add(alice.store, "pain", None, None, bob.user.id)
    rows = shopping.items(alice.store)
    assert [r["label"] for r in rows] == ["lait", "pain"]
    assert rows[0]["added_name"] == "Alice" and rows[1]["added_name"] == "Bob"
    assert shopping.count_open(alice.store) == 2
    # Any profile can check; checked items move below to-buy items.
    assert shopping.toggle(alice.store, first, bob.user.id) is True
    rows = shopping.items(alice.store)
    assert [r["label"] for r in rows] == ["pain", "lait"]
    assert rows[1]["checked_name"] == "Bob"
    assert shopping.count_open(alice.store) == 1
    assert shopping.toggle(alice.store, first, alice.user.id) is False  # uncheck
    assert shopping.count_open(alice.store) == 2
    # remove deletes a single row outright.
    shopping.remove(alice.store, first)
    assert [r["label"] for r in shopping.items(alice.store)] == ["pain"]
    with pytest.raises(memory.MemoryProblem):
        shopping.remove(alice.store, first)
    # clear soft-deletes the whole open batch.
    shopping.add(alice.store, "beurre", None, None, alice.user.id)
    assert shopping.clear(alice.store, bob.user.id) == 2
    assert shopping.items(alice.store) == []
    from services import memory_database as sql
    with sql.connection(alice.store) as db:
        # lait was hard-removed; pain + beurre were soft-cleared.
        assert db.execute("SELECT count(*) FROM shopping_items WHERE cleared_at IS NOT NULL").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM shopping_items").fetchone()[0] == 2


def test_add_validates_and_caps(people):
    alice = people("Alice")
    with pytest.raises(memory.MemoryProblem):
        shopping.add(alice.store, "   ", None, None, alice.user.id)
    with pytest.raises(memory.MemoryProblem):
        shopping.add(alice.store, "x" * 300, None, None, alice.user.id)


# ── console dispatch and interactions ────────────────────────────────
def test_courses_console_add_toggle_remove_clear(people):
    alice = people("Alice")
    console = console_for(alice)
    opened = console.handle("COURSES", colon=True)
    assert opened.get("shopping") and console.mode == "courses"
    console.handle("AJOUTE lait", colon=False)
    console.handle("AJOUTE pain", colon=False)
    assert [i["label"] for i in shopping.items(alice.store)] == ["lait", "pain"]
    console.handle("1", colon=False)  # toggle first to-buy item
    rows = shopping.items(alice.store)
    assert rows[-1]["checked_at"] is not None
    console.handle("VIDER", colon=False)
    assert console.pending["kind"] == "vider"
    console.handle("NON", colon=False)
    assert shopping.items(alice.store)  # NON keeps the list
    console.handle("VIDER", colon=False)
    console.handle("OUI", colon=False)
    assert shopping.items(alice.store) == []


def test_courses_console_remove_and_unknown_number(people):
    alice = people("Alice")
    console = console_for(alice)
    console.handle("COURSES", colon=True)
    console.handle("AJOUTE lait", colon=False)
    console.handle("AJOUTE pain", colon=False)
    assert "inconnu" in console.handle("99", colon=False)["display"]
    console.handle("1 SUPPRIME", colon=False)
    assert [i["label"] for i in shopping.items(alice.store)] == ["pain"]


def test_shopping_console_dispatched_before_memory(people):
    alice = people("Alice")
    console_for(alice)
    from services import terminal_commands
    result = terminal_commands.execute("COURSES", "fr", 10, None, None, alice, None)
    assert result.get("shopping")
    result = terminal_commands.execute("AJOUTE beurre", "fr", 10, None, None, alice, None)
    assert result.get("shopping")
    assert [i["label"] for i in shopping.items(alice.store)] == ["beurre"]


# ── /courses web route ───────────────────────────────────────────────
@pytest.fixture
def web(people, monkeypatch):
    alice = people("Alice")
    monkeypatch.delenv("MINITEL_COURSES_PIN", raising=False)
    client = admin.app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = "courses-test-token"
    return client, alice, {"csrf": "courses-test-token"}


def test_courses_page_without_pin_needs_no_login(web):
    client, alice, _ = web
    shopping.add(alice.store, "lait", "1L", None, alice.user.id)
    response = client.get("/courses")
    assert response.status_code == 200
    assert b"lait" in response.data and b"LISTE DE COURSES" in response.data
    # No admin login session was ever set.
    with client.session_transaction() as session:
        assert not session.get("logged_in")


def test_courses_post_requires_csrf(web):
    client, alice, headers = web
    assert client.post("/courses/add", data={"label": "lait"}).status_code == 403
    assert client.post("/courses/add", data={"label": "lait", "csrf": "wrong"}).status_code == 403
    assert client.post("/courses/add", data={"label": "lait", **headers}).status_code == 302
    assert [i["label"] for i in shopping.items(alice.store)] == ["lait"]


def test_courses_toggle_and_clear_mutate_the_database(web):
    client, alice, headers = web
    item = shopping.add(alice.store, "lait", None, None, alice.user.id)
    assert client.post(f"/courses/toggle/{item}", data=headers).status_code == 302
    assert shopping.items(alice.store)[0]["checked_at"] is not None
    assert client.post("/courses/clear", data=headers).status_code == 302
    assert shopping.items(alice.store) == []


def test_courses_html_escapes_item_labels(web):
    client, alice, _ = web
    shopping.add(alice.store, "<script>alert(1)</script>", None, None, alice.user.id)
    response = client.get("/courses")
    assert b"<script>alert(1)</script>" not in response.data
    assert b"&lt;script&gt;" in response.data


def test_courses_pin_gate(web, monkeypatch):
    client, alice, headers = web
    monkeypatch.setenv("MINITEL_COURSES_PIN", "1234")
    shopping.add(alice.store, "lait", None, None, alice.user.id)
    locked = client.get("/courses")
    assert locked.status_code == 200 and b"PIN" in locked.data and b"lait" not in locked.data
    assert client.post("/courses/add", data={"label": "x", **headers}).status_code == 403
    assert client.post("/courses/unlock", data={"pin": "0000", **headers}).status_code == 403
    assert client.post("/courses/unlock", data={"pin": "1234", **headers}).status_code == 302
    unlocked = client.get("/courses")
    assert b"lait" in unlocked.data
    assert client.post("/courses/add", data={"label": "pain", **headers}).status_code == 302
