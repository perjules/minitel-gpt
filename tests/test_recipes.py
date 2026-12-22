"""Recipe register: schema v4 migration, CRUD/ownership, scaling, model adapters,
console walk-through and the chat proposal harness. Real temporary SQLite, mocked
models, no network."""

import json
import os
import sqlite3
from unittest.mock import Mock

import pytest
from test_rose_echo import submitted
from test_terminal_startup import FakeSerial

from services import conversation_store as history
from services import memory_database as sql
from services import memory_session as sessions
from services import minitel_chatgpt as chat
from services import persistent_memory as memory
from services import recipe_console, recipes, terminal_display, terminal_documents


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


def sample(title="Naan", servings=4):
    return {
        "title": title,
        "servings": servings,
        "ingredients": [
            {"name": "farine", "amount": 200.0, "unit": "g", "note": None},
            {"name": "yaourt", "amount": None, "unit": None, "note": "nature"},
        ],
        "material": [{"name": "poele", "note": None}],
        "steps": ["Melanger.", "Cuire.", "Servir."],
        "sources": [{"title": "source", "url": "https://example.invalid/r"}],
    }


def console_for(subject, model=None):
    console = recipe_console.Session(subject, model or Mock())
    subject.recipes = console
    return console


# ── schema v4 migration ──────────────────────────────────────────────
def test_fresh_database_starts_at_schema_4(people):
    alice = people("Alice")
    with sql.connection(alice.store) as db:
        assert db.execute("SELECT version FROM memory_schema").fetchone()[0] == 4
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"recipes", "shopping_items"} <= tables
    # Fresh databases have nothing to back up.
    assert not (alice.store.root / "users.before-v4.sqlite3").exists()


def test_v3_to_v4_migration_backs_up_and_is_idempotent(people):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    path = alice.store.root / "users.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE recipes")
        db.execute("DROP TABLE shopping_items")
        db.execute("UPDATE memory_schema SET version=3")
    with sql.connection(alice.store) as db:
        assert db.execute("SELECT version FROM memory_schema").fetchone()[0] == 4
    backup = alice.store.root / "users.before-v4.sqlite3"
    assert backup.exists() and backup.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(backup) as db:
        assert db.execute("SELECT version FROM memory_schema").fetchone()[0] == 3
    before = backup.read_bytes()
    with sql.connection(alice.store) as db:  # idempotent; backup not overwritten
        assert db.execute("SELECT version FROM memory_schema").fetchone()[0] == 4
    assert backup.read_bytes() == before


def test_v4_backup_failure_aborts_without_partial_state(people):
    alice = people("Alice")
    path = alice.store.root / "users.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE recipes")
        db.execute("DROP TABLE shopping_items")
        db.execute("UPDATE memory_schema SET version=3")
    os.makedirs(alice.store.root / "users.before-v4.sqlite3")  # invalid destination
    with pytest.raises(memory.MemoryProblem), sql.connection(alice.store):
        pass
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version FROM memory_schema").fetchone()[0] == 3
        assert not db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='recipes'").fetchone()


def test_unsupported_schema_version_still_refused(people):
    alice = people("Alice")
    path = alice.store.root / "users.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("UPDATE memory_schema SET version=999")
    with pytest.raises(memory.MemoryProblem, match="Version"), sql.connection(alice.store):
        pass


# ── CRUD and ownership ───────────────────────────────────────────────
def test_crud_and_household_read_with_owner_only_writes(people):
    alice, bob = people("Alice"), people("Bob")
    recipe_id = recipes.insert_recipe(alice.store, alice.user.id, sample())
    listed = recipes.list_recipes(alice.store)
    assert [r["title"] for r in listed] == ["Naan"]
    assert listed[0]["owner_name"] == "Alice"
    # Every profile reads every recipe.
    assert recipes.get_recipe(bob.store, recipe_id)["title"] == "Naan"
    # Only the owner (or an admin) writes.
    with pytest.raises(memory.MemoryProblem, match="proprietaire"):
        recipes.update_recipe(bob.store, recipe_id, bob.user.id, sample("Other"))
    with pytest.raises(memory.MemoryProblem, match="proprietaire"):
        recipes.delete_recipe(bob.store, recipe_id, bob.user.id)
    recipes.update_recipe(alice.store, recipe_id, alice.user.id, sample("Naan au sesame"))
    assert recipes.get_recipe(alice.store, recipe_id)["title"] == "Naan au sesame"
    recipes.update_recipe(bob.store, recipe_id, bob.user.id, sample("Admin"), admin=True)
    assert recipes.get_recipe(alice.store, recipe_id)["title"] == "Admin"
    recipes.delete_recipe(alice.store, recipe_id, alice.user.id)
    assert recipes.get_recipe(alice.store, recipe_id) is None
    assert recipes.list_recipes(alice.store) == []


def test_insert_rejects_invalid_recipes(people):
    alice = people("Alice")
    for bad in (
        {**sample(), "unknown": 1},
        {**sample(), "ingredients": [{"name": "x", "amount": "lots", "unit": None, "note": None}]},
        {**sample(), "ingredients": [], "steps": []},
        {**sample(), "servings": 0},
    ):
        with pytest.raises((ValueError, memory.MemoryProblem)):
            recipes.insert_recipe(alice.store, alice.user.id, bad)
    assert recipes.count_recipes(alice.store) == 0


# ── scaling ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("amount,factor_target,expected", [
    (200.0, 8, "400"),       # 200 * 2
    (200.0, 6, "300"),       # 200 * 3/2
    (1.0, 8, "2"),           # 1 * 2
    (3.0, 6, "4 ½"),         # 3 * 3/2 = 4.5
    (1.0, 3, "¾"),           # 1 * 3/4
    (2.0, 3, "1 ½"),         # 2 * 3/4
])
def test_scaling_arithmetic(amount, factor_target, expected):
    recipe = sample(servings=4)
    recipe["ingredients"] = [{"name": "x", "amount": amount, "unit": "g", "note": None}]
    working = recipes.scale_recipe(recipe, factor_target)
    assert recipes.format_amount(working["ingredients"][0]["amount"]) == expected


def test_scaling_free_text_and_fractions():
    working = recipes.scale_recipe(sample(servings=4), 6)
    assert working["servings"] == 6
    # amount null passes through unchanged and is flagged free text on display.
    assert working["ingredients"][1]["amount"] is None
    assert "quantite libre" in recipes.format_ingredient(working["ingredients"][1])
    assert recipes.format_ingredient(working["ingredients"][0]).startswith("300")
    assert recipes.format_amount(1 / 3) == "⅓"
    assert recipes.format_amount(2 / 3) == "⅔"
    assert recipes.format_amount(0.25) == "¼"
    assert recipes.format_amount(0.2) == "0.2"


def test_scaling_requires_known_servings():
    recipe = sample(servings=None)
    with pytest.raises(memory.MemoryProblem):
        recipes.scale_recipe(recipe, 6)


# ── extraction validation (mocked model) ─────────────────────────────
def test_extract_normalizes_good_json_and_rejects_bad(people, monkeypatch):
    model = recipes.Model()
    complete = Mock(return_value=json.dumps(sample()))
    monkeypatch.setattr(model.client, "complete", complete)
    deadline = 10**18
    cleaned = model.extract("une recette", "fr", deadline)
    assert cleaned["title"] == "Naan" and len(cleaned["steps"]) == 3
    assert complete.call_count == 1
    for bad in (
        '{"title":"X","servings":1,"ingredients":[],"material":[],"steps":["s"],"sources":[],"extra":1}',
        '{"title":"X","servings":1,"ingredients":[{"name":"a","amount":"x","unit":null,"note":null}],"material":[],"steps":[],"sources":[]}',
        'not json',
        '{"title":"X","servings":1,"ingredients":[],"material":[],"steps":[],"sources":[]}',
    ):
        complete.return_value = bad
        with pytest.raises(memory.MemoryProblem):
            model.extract("x", "fr", deadline)


def test_extract_failure_degrades_to_local_message(people, monkeypatch):
    from services.gmail_auth import GmailError
    model = recipes.Model()
    monkeypatch.setattr(model.client, "complete", Mock(side_effect=GmailError("timeout")))
    with pytest.raises(memory.MemoryProblem, match="Extraction indisponible"):
        model.extract("x", "fr", 10**18)


# ── console walk-through and substitution flow ───────────────────────
def test_console_list_open_navigate_scale_and_save(people):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    console = console_for(alice)
    assert "Naan" in console.handle("RECETTES", colon=True)["display"]
    opened = console.handle("RECETTE 1", colon=True)
    assert console.mode == "detail" and opened.get("recipe_nav")
    assert "ETAPE 1/3" in opened["display"]
    assert "ETAPE 2/3" in console.handle("SUITE", colon=True)["display"]
    assert "ETAPE 3/3" in console.handle("SUITE", colon=True)["display"]
    assert "ETAPE 2/3" in console.handle("RETOUR", colon=True)["display"]
    console.handle("POUR 6", colon=True)
    assert console.working["servings"] == 6 and console.dirty
    assert "INGREDIENTS" in console.handle("INGREDIENTS", colon=True)["display"].upper()
    saved = console.handle("ENREGISTRER", colon=True)
    assert "enregistree" in saved["display"]
    assert recipes.count_recipes(alice.store) == 2
    assert not console.dirty


def test_substitution_proposal_oui_applies_to_working_copy_only(people):
    alice = people("Alice")
    recipe_id = recipes.insert_recipe(alice.store, alice.user.id, sample())
    model = Mock()
    model.chef.return_value = {
        "substitutions": [{"index": 0, "name": "huile", "amount": 2, "unit": "c. a s.", "note": None}],
        "explanation": "Plus leger.",
    }
    console = console_for(alice, model)
    console.handle("RECETTE 1", colon=True)
    proposal = console.handle("remplace la farine par de l'huile", colon=False)
    assert console.pending and console.pending["kind"] == "substitution"
    assert "OUI" in proposal["display"]
    applied = console.handle("OUI", colon=False)
    assert "appliquee" in applied["display"]
    assert console.working["ingredients"][0]["name"] == "huile"
    # The stored register row is untouched by the working-copy substitution.
    assert recipes.get_recipe(alice.store, recipe_id)["ingredients"][0]["name"] == "farine"


def test_substitution_non_discards(people):
    alice = people("Alice")
    recipe_id = recipes.insert_recipe(alice.store, alice.user.id, sample())
    model = Mock()
    model.chef.return_value = {
        "substitutions": [{"index": 0, "name": "huile", "amount": 2, "unit": None, "note": None}],
        "explanation": "x",
    }
    console = console_for(alice, model)
    console.handle("RECETTE 1", colon=True)
    console.handle("remplace la farine", colon=False)
    console.handle("NON", colon=False)
    assert console.pending is None
    assert console.working is None or console.working["ingredients"][0]["name"] == "farine"
    assert recipes.get_recipe(alice.store, recipe_id)["ingredients"][0]["name"] == "farine"


def test_chef_question_and_failure_message(people):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    model = Mock()
    model.chef.return_value = "Cuire 2 minutes."
    console = console_for(alice, model)
    console.handle("RECETTE 1", colon=True)
    assert "Cuire 2 minutes." in console.handle("combien de temps ?", colon=False)["display"]
    model.chef.side_effect = memory.MemoryProblem("Chef indisponible.")
    assert "Chef indisponible." in console.handle("une question ?", colon=False)["display"]


def test_acheter_bridge_adds_scaled_ingredients_after_oui(people):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    from services import shopping
    console = console_for(alice)
    console.handle("RECETTE 1", colon=True)
    console.handle("POUR 6", colon=True)
    console.handle("ACHETER", colon=True)
    assert console.pending["kind"] == "achater"
    console.handle("OUI", colon=False)
    labels = [i["label"] for i in shopping.items(alice.store)]
    assert "farine" in labels and "yaourt" in labels


# ── routing precedence ───────────────────────────────────────────────
def test_bare_recette_not_routed_to_memory_but_explicit_save_is(people, monkeypatch):
    alice = people("Alice")
    monkeypatch.setattr(chat, "PROVIDER", "mistral")
    monkeypatch.setattr(chat.pronote, "backend", lambda: None)
    monkeypatch.setattr(chat.mistral_answers, "answer", lambda *a, **k: {
        "status": "ok", "text": "Une recette.", "chunks": [], "references": []})
    monkeypatch.setattr(recipes.Model, "extract",
                        Mock(side_effect=memory.MemoryProblem("indisponible")))
    calls = []
    original = alice.handle
    alice.handle = lambda *a, **k: (calls.append(a[0]), original(*a, **k))[1]
    result = chat.call_answer("persona", [{"role": "user", "content": "une recette de gateau"}],
                              "fr", ("conversations", False, 30), "", memory=alice)
    assert not calls and not result.get("memory")
    assert sessions.explicit_request("une recette de gateau") is False
    assert sessions.explicit_request("ENREGISTRE cette recette") is True
    result = chat.call_answer("persona", [{"role": "user", "content": "ENREGISTRE cette recette"}],
                              "fr", ("conversations", False, 30), "", memory=alice)
    assert calls and result.get("memory")


def test_recipe_commands_dispatch_before_memory(people):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    console_for(alice)
    from services import terminal_commands
    result = terminal_commands.execute("RECETTES", "fr", 10, None, None, alice, None)
    assert result.get("recipe") and "Naan" in result["display"]
    result = terminal_commands.execute("COURSES", "fr", 10, None, None, alice, None)
    assert result.get("shopping")


# ── chat proposal harness ────────────────────────────────────────────
def _ordinary_answer(monkeypatch, text="Voici une recette de gateau."):
    monkeypatch.setattr(chat, "PROVIDER", "mistral")
    monkeypatch.setattr(chat.pronote, "backend", lambda: None)
    monkeypatch.setattr(chat.mistral_answers, "answer", lambda *a, **k: {
        "status": "ok", "text": text, "chunks": [], "references": []})


def test_chat_proposal_one_bounded_call_and_oui_inserts(people, monkeypatch):
    alice = people("Alice")
    _ordinary_answer(monkeypatch)
    extract = Mock(return_value=sample("Gateau"))
    monkeypatch.setattr(recipes.Model, "extract", extract)
    result = chat.call_answer("persona", [{"role": "user", "content": "une recette de gateau"}],
                              "fr", ("conversations", False, 30), "", memory=alice)
    proposal = result.get("recipe_proposal")
    assert proposal and proposal["recipe"]["title"] == "Gateau"
    assert extract.call_count == 1  # one bounded call, at most one proposal
    # OUI inserts with the current owner and records on the recipe channel.
    recipe_id = recipe_console.save_proposal(alice, proposal["recipe"])
    stored = recipes.get_recipe(alice.store, recipe_id)
    assert stored["owner_user_id"] == alice.user.id
    _, messages = history.read_session(alice.store, alice.user.id, alice.session_id)
    events = [m for m in messages if m["channel"] == "recipe"]
    assert events and all(m["learning"] == "excluded" for m in events)


def test_chat_proposal_model_failure_means_no_proposal(people, monkeypatch):
    alice = people("Alice")
    _ordinary_answer(monkeypatch)
    monkeypatch.setattr(recipes.Model, "extract",
                        Mock(side_effect=memory.MemoryProblem("Extraction indisponible.")))
    result = chat.call_answer("persona", [{"role": "user", "content": "une recette de gateau"}],
                              "fr", ("conversations", False, 30), "", memory=alice)
    assert "recipe_proposal" not in result
    assert result["turn"]["content"] == "Voici une recette de gateau."


def test_chat_proposal_ignores_non_recipe_answers(people, monkeypatch):
    alice = people("Alice")
    _ordinary_answer(monkeypatch, text="Bonjour, comment allez-vous ?")
    extract = Mock(return_value=sample())
    monkeypatch.setattr(recipes.Model, "extract", extract)
    result = chat.call_answer("persona", [{"role": "user", "content": "bonjour"}],
                              "fr", ("conversations", False, 30), "", memory=alice)
    assert "recipe_proposal" not in result
    extract.assert_not_called()


def test_recipe_console_exchanges_never_enter_learning(people):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    console = console_for(alice)
    console.handle("RECETTES", colon=True)
    # Archive a console turn on the recipe channel via the session journal.
    recipe_console._archive(alice, "user", "RECETTES")
    _, messages = history.read_session(alice.store, alice.user.id, alice.session_id)
    recipe_rows = [m for m in messages if m["channel"] == "recipe"]
    assert recipe_rows
    assert all(m["learning"] == "excluded" for m in recipe_rows)


# ── chef answer parsing: raw model JSON never reaches the CRT ────────
SUBSTITUTION_JSON = json.dumps({
    "substitutions": [{"index": 0, "name": "huile", "amount": 2, "unit": "c. a s.", "note": None}],
    "explanation": "Plus leger.",
})


def chef_console(alice, monkeypatch, raw):
    model = recipes.Model()
    monkeypatch.setattr(model.client, "complete", Mock(return_value=raw))
    console = console_for(alice, model)
    console.handle("RECETTE 1", colon=True)
    return console


def test_chef_fenced_substitution_json_proposes_and_applies(people, monkeypatch):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    console = chef_console(alice, monkeypatch, "```json\n" + SUBSTITUTION_JSON + "\n```")
    proposal = console.handle("remplace la farine par de l'huile", colon=False)
    assert "SUBSTITUTION PROPOSEE" in proposal["display"]
    assert "```" not in proposal["display"] and '"substitutions"' not in proposal["display"]
    applied = console.handle("OUI", colon=False)
    assert "appliquee" in applied["display"]
    assert console.working["ingredients"][0]["name"] == "huile"


def test_chef_answer_object_and_fenced_text_render_as_plain_text(people, monkeypatch):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    console = chef_console(alice, monkeypatch, '{"answer": "Cuire 5 minutes de plus."}')
    display = console.handle("combien de temps ?", colon=False)["display"]
    assert "Cuire 5 minutes de plus." in display
    assert '{"answer"' not in display
    model = recipes.Model()
    complete = Mock(return_value="```\nCuire doucement.\n```")
    monkeypatch.setattr(model.client, "complete", complete)
    console = console_for(alice, model)
    console.handle("RECETTE 1", colon=True)
    display = console.handle("une question ?", colon=False)["display"]
    assert "Cuire doucement." in display and "```" not in display


def test_chef_json_list_extra_key_and_garbage_degrade_to_fixed_message(people, monkeypatch):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    model = recipes.Model()
    complete = Mock()
    monkeypatch.setattr(model.client, "complete", complete)
    console = console_for(alice, model)
    console.handle("RECETTE 1", colon=True)
    for raw in (
        '[{"index": 0, "name": "huile"}]',                        # JSON list
        '{"substitutions": [], "explanation": "x", "extra": 1}',   # extra top-level key
        '{"answer": 42}',                                          # no usable text field
        '{not valid json',                                         # JSON-shaped garbage
        '```json\n{"answer": 42}\n```',                            # fenced, still unusable
        '   ',                                                     # empty
    ):
        complete.return_value = raw
        display = console.handle("une question ?", colon=False)["display"]
        assert "Chef indisponible." in display
        if raw.strip():
            assert raw.strip()[:20] not in display


def test_chef_plain_text_still_passes_through(people, monkeypatch):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    console = chef_console(alice, monkeypatch, "Cuire 2 minutes.")
    assert "Cuire 2 minutes." in console.handle("une question ?", colon=False)["display"]


# ── proposal gate: plausible recipes only, no English "four" ─────────
def test_recipe_keywords_ignore_english_four_but_keep_french_oven():
    assert not recipes.recipe_keywords("See you at four o'clock")
    assert not recipes.recipe_keywords("I have four cats")
    assert not recipes.recipe_keywords("The four seasons")
    assert recipes.recipe_keywords("Quelle temperature au four ?")
    assert recipes.recipe_keywords("Sortie du four apres 20 minutes")
    assert recipes.recipe_keywords("une recette de gateau")
    assert recipes.recipe_keywords("les ingredients")
    assert recipes.recipe_keywords("cuisson lente")


def test_chat_proposal_requires_ingredients_and_steps(people, monkeypatch):
    alice = people("Alice")
    _ordinary_answer(monkeypatch)
    for incomplete in ({**sample(), "ingredients": []}, {**sample(), "steps": []}):
        monkeypatch.setattr(recipes.Model, "extract", Mock(return_value=incomplete))
        result = chat.call_answer("persona", [{"role": "user", "content": "une recette de gateau"}],
                                  "fr", ("conversations", False, 30), "", memory=alice)
        assert "recipe_proposal" not in result


def test_chat_proposal_ignores_english_four_questions(people, monkeypatch):
    alice = people("Alice")
    _ordinary_answer(monkeypatch, text="See you at four o'clock.")
    extract = Mock(return_value=sample())
    monkeypatch.setattr(recipes.Model, "extract", extract)
    result = chat.call_answer("persona", [{"role": "user", "content": "See you at four"}],
                              "fr", ("conversations", False, 30), "", memory=alice)
    assert "recipe_proposal" not in result
    extract.assert_not_called()


# ── proposal bridge into the console ─────────────────────────────────
def test_open_saved_bridges_chat_save_into_console(people):
    alice = people("Alice")
    recipe_id = recipe_console.save_proposal(alice, sample("Gateau"))
    opened = recipe_console.open_saved(alice, recipe_id)
    assert opened and opened.get("recipe_nav")
    assert "ETAPE 1/3" in opened["display"]
    console = recipe_console.active(alice)
    assert console is not None and console.mode == "detail" and console.view == "step"
    assert console.recipe["title"] == "Gateau" and not console.dirty
    # The walk-through continues exactly like :RECETTE n.
    assert "ETAPE 2/3" in console.handle("SUITE", colon=False)["display"]


def test_open_detail_unsaved_working_copy_can_be_saved_later(people):
    alice = people("Alice")
    opened = recipe_console.open_detail(alice, None, working=sample("Tarte"), dirty=True,
                                       notice="Copie non enregistree.")
    assert "ETAPE 1/3" in opened["display"]
    console = recipe_console.active(alice)
    assert console.working["title"] == "Tarte" and console.recipe is None and console.dirty
    # Chef questions work on the unsaved copy (no stored row behind it).
    model = Mock()
    model.chef.return_value = "Cuire 20 minutes."
    console.model = model
    assert "Cuire 20 minutes." in console.handle("combien de temps ?", colon=False)["display"]
    saved = console.handle("ENREGISTRER", colon=True)
    assert "enregistree" in saved["display"]
    assert recipes.count_recipes(alice.store) == 1
    assert not console.dirty
    # No "Adaptee de" source: the copy was never a stored recipe.
    assert recipes.list_recipes(alice.store)[0]["sources"] == sample("Tarte")["sources"]


def proposal_for(title="Gateau"):
    recipe = sample(title)
    return {"recipe": recipe,
            "preview": f"{title} - {len(recipe['ingredients'])} ingredients, {len(recipe['steps'])} etapes"}


def test_proposal_reply_oui_saves_and_bridges_into_console(people):
    alice = people("Alice")
    term = chat.Term(FakeSerial(submitted("OUI")))
    chat.show_response(term, "Voici la recette.\n\nENREGISTRER CETTE RECETTE ? OUI/NON")
    mark, action = chat._recipe_proposal_reply(term, alice, proposal_for(), "fr")
    assert action == "envoi"
    assert mark and "ETAPE 1/3" in mark["display"]
    assert recipes.count_recipes(alice.store) == 1
    console = recipe_console.active(alice)
    assert console is not None and console.mode == "detail" and not console.dirty


def test_proposal_reply_non_then_oui_opens_unsaved_working_copy(people):
    alice = people("Alice")
    term = chat.Term(FakeSerial(submitted("NON") + submitted("OUI")))
    chat.show_response(term, "Voici la recette.\n\nENREGISTRER CETTE RECETTE ? OUI/NON")
    mark, action = chat._recipe_proposal_reply(term, alice, proposal_for(), "fr")
    assert action == "envoi"
    assert mark and "ETAPE 1/3" in mark["display"]
    assert recipes.count_recipes(alice.store) == 0  # nothing saved without OUI
    console = recipe_console.active(alice)
    assert console is not None and console.dirty and console.working["title"] == "Gateau"
    # :ENREGISTRER saves the working copy later.
    console.handle("ENREGISTRER", colon=True)
    assert recipes.count_recipes(alice.store) == 1


def test_proposal_reply_non_then_non_continues_ordinary_chat(people):
    alice = people("Alice")
    term = chat.Term(FakeSerial(submitted("NON") + submitted("NON")))
    chat.show_response(term, "Voici la recette.\n\nENREGISTRER CETTE RECETTE ? OUI/NON")
    mark, action = chat._recipe_proposal_reply(term, alice, proposal_for(), "fr")
    assert (mark, action) == (None, "envoi")
    assert recipes.count_recipes(alice.store) == 0
    assert recipe_console.active(alice) is None


def test_proposal_confirmation_read_rearms_idle_deadline(people, monkeypatch):
    alice = people("Alice")
    term = chat.Term(FakeSerial(b""))
    chat.show_response(term, "Answer")
    now = 0.0
    keys = iter([("timeout", None), ("timeout", None)]
                + [("char", code) for code in b"OUI"] + [("char", chat.CR)])

    def read_key(wait):
        nonlocal now
        kind, code = next(keys)
        now += (chat.IDLE_TIMEOUT + 10) if kind == "timeout" else wait
        return kind, code

    with monkeypatch.context() as clock:
        clock.setattr(terminal_display.time, "monotonic", lambda: now)
        clock.setattr(term, "read_key", read_key)
        # Idle gaps during the confirmation read re-arm the deadline (park).
        mark, action = chat._recipe_proposal_reply(term, alice, proposal_for(), "fr")
    assert action == "envoi" and mark and "ETAPE 1/3" in mark["display"]


# ── console navigation: way back from the list views ─────────────────
def test_etape_and_bare_suite_return_to_the_same_step(people):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    console = console_for(alice)
    console.handle("RECETTE 1", colon=True)
    assert "ETAPE 2/3" in console.handle("SUITE", colon=True)["display"]
    ingredients = console.handle("INGREDIENTS", colon=True)
    assert "INGREDIENTS" in ingredients["display"].upper()
    assert ":ETAPE" in ingredients["display"]
    assert not ingredients.get("recipe_nav")  # the document reader keeps paging
    back = console.handle("ETAPE", colon=True)
    assert "ETAPE 2/3" in back["display"] and console.view == "step"
    assert "ETAPE 2/3" in console.handle("ETAPES", colon=True)["display"]
    # Bare SUITE/RETOUR on a list view return to the instructions without
    # skipping a step.
    console.handle("INGREDIENTS", colon=True)
    bare = console.handle("SUITE", colon=False)
    assert "ETAPE 2/3" in bare["display"] and console.view == "step"
    console.handle("MATERIEL", colon=True)
    material = console.handle("MATERIEL", colon=True)
    assert ":ETAPE" in material["display"]
    back = console.handle("RETOUR", colon=False)
    assert "ETAPE 2/3" in back["display"] and console.view == "step"
    assert ":ETAPE" in recipe_console.HELP_DETAIL


# ── parked recipe document reads (idle pause mid-console) ────────────
def test_parked_recipe_document_read_preserves_console_position(people, monkeypatch):
    alice = people("Alice")
    recipes.insert_recipe(alice.store, alice.user.id, sample())
    console = console_for(alice)
    console.handle("RECETTE 1", colon=True)
    console.handle("SUITE", colon=True)  # ETAPE 2/3
    step_display = console._step_display()["display"]
    term = chat.Term(FakeSerial(b""))
    now = 0.0
    keys = iter([("timeout", None)] * 3
                + [("char", code) for code in b"SUITE"] + [("char", chat.CR)])

    def read_key(wait):
        nonlocal now
        kind, code = next(keys)
        now += (chat.IDLE_TIMEOUT + 10) if kind == "timeout" else wait
        return kind, code

    with monkeypatch.context() as clock:
        clock.setattr(terminal_display.time, "monotonic", lambda: now)
        clock.setattr(term, "read_key", read_key)
        # Several idle deadlines pass while parked on the recipe document.
        assert terminal_documents.read(term, step_display, navigation_mode=True,
                                      park=True) == ("SUITE", "envoi")
    # The console session survived the pause: same recipe, step and view.
    assert console.mode == "detail" and console.view == "step" and console.step == 1
    assert "ETAPE 3/3" in console.handle("SUITE", colon=False)["display"]
