"""Terminal session recall: real temporary SQLite, mocked model, no network."""

from unittest.mock import Mock

import pytest

from services import conversation_store as history
from services import memory_session as sessions
from services import minitel_chatgpt as chat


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


def chat_session(make, name, question, answer, reason="sommaire"):
    subject = make(name)
    subject.record("user", question)
    subject.record("assistant", answer)
    subject.close(reason=reason)
    return subject


def test_sessions_lists_own_closed_conversations_only(people):
    chat_session(people, "Alice", "Recette de buche au chocolat ?", "Etapes de la buche.")
    chat_session(people, "Bob", "Projet de vacances a Biarritz", "Reponse de Bob.")
    fresh = people("Alice")
    result = fresh.recall_command("SESSIONS", "fr")
    assert result["turn"] is None and result["session_recall"] is True and "restore" not in result
    assert "Recette de buche" in result["display"]
    assert "Biarritz" not in result["display"]
    assert ":REPRENDRE" in result["display"]


def test_reprendre_restores_chat_context_in_new_session(people):
    chat_session(people, "Alice", "Recette de buche ?", "Etapes de la buche.")
    fresh = people("Alice")
    listing = fresh.recall_command("SESSIONS", "fr")
    number = listing["display"].splitlines()[1].split(".", 1)[0]
    result = fresh.recall_command("REPRENDRE " + number, "fr")
    assert result["session_recall"] is True
    assert result["restore"] == [
        {"role": "user", "content": "Recette de buche ?"},
        {"role": "assistant", "content": "Etapes de la buche."},
    ]
    assert "VOUS" in result["display"] and "IA" in result["display"]
    assert chat.mistral_answers.bound_history(result["restore"])


def test_bare_reprendre_takes_most_recent_and_rejects_unknown_numbers(people):
    chat_session(people, "Alice", "Premiere question", "Premiere reponse")
    chat_session(people, "Alice", "Deuxieme question", "Deuxieme reponse")
    fresh = people("Alice")
    result = fresh.recall_command("REPRENDRE", "fr")
    assert result["restore"][0]["content"] == "Deuxieme question"
    unknown = fresh.recall_command("REPRENDRE 99", "fr")
    assert unknown["session_recall"] is True and "restore" not in unknown
    assert "Numero" in unknown["display"]


def test_replay_is_chat_channel_only_and_owner_scoped(people):
    first = chat_session(people, "Alice", "Question archivee", "Reponse archivee")
    turns = history.replay(first.store, first.user.id, first.session_id)
    assert [turn["role"] for turn in turns] == ["user", "assistant"]
    bob = people("Bob")
    with pytest.raises(KeyError):
        history.replay(bob.store, bob.user.id, first.session_id)
    assert history.list_closed_sessions(bob.store, bob.user.id) == []


def test_memory_channel_only_sessions_are_not_listed(people):
    subject = people("Alice")
    subject.record("user", "Inventaire memoire", "memory")
    subject.record("assistant", "Inventaire vide.", "memory")
    subject.close(reason="closed")
    fresh = people("Alice")
    result = fresh.recall_command("SESSIONS", "fr")
    assert "Aucune conversation archivee" in result["display"]


def test_keyboard_dispatch_reaches_recall_without_model(people, monkeypatch):
    chat_session(people, "Alice", "Recette de buche ?", "Etapes de la buche.")
    fresh = people("Alice")
    model = Mock(side_effect=AssertionError("general model must not be called"))
    monkeypatch.setattr(chat.mistral_answers, "answer", model)
    result = chat.call_answer("", [{"role": "user", "content": "SESSIONS"}], "fr",
                              ("conversations", False, 10), "", memory=fresh,
                              keyboard_mode=True, fixed_command=True)
    assert result["turn"] is None and result["session_recall"] is True
    assert "Recette de buche" in result["display"]
    resumed = chat.call_answer("", [{"role": "user", "content": "REPRENDRE"}], "fr",
                               ("conversations", False, 10), "", memory=fresh,
                               keyboard_mode=True, fixed_command=True)
    assert resumed["restore"]
    model.assert_not_called()
