"""Drive the real keyboard decoder, hidden echo and pager using synthetic data."""

from unittest.mock import Mock

import pytest
from test_rose_echo import submitted
from test_terminal_display import VisibleUART
from test_terminal_startup import fn, login_keys

from services import intelligence, terminal_display
from services import minitel_chatgpt as chat
from services import vibe_terminal as vibe


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(chat.time, "sleep", lambda _: None)
    monkeypatch.setattr(intelligence, "controller", intelligence.Controller(tmp_path))
    sock = Mock()
    sock.__enter__ = Mock(return_value=sock)
    sock.__exit__ = Mock(return_value=False)
    sock.makefile.return_value = sock
    monkeypatch.setattr(vibe, "socket", Mock(socket=lambda *_: sock))
    api = Mock()
    monkeypatch.setattr(vibe, "Client", lambda _: api)
    return api


def test_explicit_dispatch_only(monkeypatch):
    run = Mock(return_value="sommaire")
    monkeypatch.setattr(vibe, "run", run)
    from test_terminal_startup import StartupTests

    helper = StartupTests()
    _, calls = helper.run_session(
        login_keys("fr") + submitted(":") + submitted("VIBE") + submitted(":VIBE")
    )
    assert run.call_count == 2 and not calls


def test_password_denied_and_echo_restored(setup):
    setup.call.return_value = {"ok": False}
    uart = VisibleUART(submitted("private phrase"), direct=True)
    original = uart.routes.copy()
    term = chat.Term(uart)
    assert "verrouille" in vibe.run(term, "fr")
    assert b"private phrase" not in uart.output
    assert not any(n for _, n in uart.echo)
    assert uart.routes == original and term.view is None
    assert setup.call.call_count == 1


def test_echo_failure_refuses_input(setup):
    uart = VisibleUART()
    uart.ignore_off = True
    assert "verrouille" in vibe.run(chat.Term(uart), "fr")
    setup.call.assert_not_called()


def test_chat_paging_commands_and_clear(setup):
    intelligence.save_vibe_aliases({str(n): f"alias-{n}" for n in intelligence.LEVELS})
    current = {}

    def call(op, **q):
        if op == "login":
            return {"ok": True}
        if op == "submit":
            current.update(
                state="finished",
                model=q["model"],
                run="r",
                sid="native",
                events={},
                title="test",
                answer="\n".join(f"Page line {n}" for n in range(55)),
            )
        return {"selected": "key", "row": current.copy()}

    setup.call.side_effect = call
    uart = VisibleUART(
        submitted("private phrase")
        + submitted("ordinary task")
        + fn(chat.K_SUITE)
        + fn(chat.K_RETOUR)
        + submitted(":")
        + submitted("ETAT")
        + submitted(":BOGUS")
        + fn(chat.K_SOMMAIRE)
    )
    term = chat.Term(uart)
    assert vibe.run(term, "fr") == "sommaire"
    calls = [c for c in setup.call.call_args_list if c.args[0] == "submit"]
    assert len(calls) == 1 and calls[0].kwargs["model"] == "alias-5"
    assert calls[0].kwargs["prompt"] == "ordinary task"
    assert b"Page line 22" in uart.output and b"native" in uart.output
    assert b"private phrase" not in uart.output and not term.prompt_history.items
    assert term.view is None and not any("Page line" in line for line in uart.lines())


def test_live_update_preserves_draft_and_page(setup):
    uart = VisibleUART()
    view = terminal_display.View(chat.Term(uart), "start").install()
    view.buffer = list("unfinished")
    answer = "\n".join(str(i) for i in range(60))
    view.replace_document(answer)
    view.move(1)
    view.replace_document(answer)
    assert view.page == 1 and "".join(view.buffer) == "unfinished"


def test_expired_guard_and_no_raw_control_bytes():
    guard = vibe.Guard()
    guard.deadline = 0
    with pytest.raises(vibe.Locked):
        guard.check()
    row = {
        "state": "running",
        "model": "small",
        "started": 0,
        "events": {"1": "tool\x0c"},
    }
    assert "\x0c" not in vibe.document(row, "answer", "", 39, 18)


def test_session_menu_casier_and_stop_are_local(setup):
    def call(op, **q):
        if op == "login":
            return {"ok": True}
        if op == "sessions":
            return {"sessions": [["local-key", "first", "small"]]}
        return {"selected": "", "row": None}

    setup.call.side_effect = call
    uart = VisibleUART(
        submitted("private phrase")
        + submitted(":SESSIONS")
        + submitted(":REPRENDRE 1")
        + submitted(":NOUVEAU")
        + submitted(":STOP")
        + submitted(":CASIER")
        + submitted("read report")
        + submitted(":LOGOUT")
    )
    assert vibe.run(chat.Term(uart), "fr") == "logout"
    calls = [c for c in setup.call.call_args_list if c.args[0] != "status"]
    assert [c.args[0] for c in calls] == [
        "login",
        "sessions",
        "select",
        "new",
        "stop",
        "submit",
    ]
    assert calls[2].kwargs["key"] == "local-key"
    assert vibe.CASIER in calls[-1].kwargs["prompt"]
    assert calls[-1].kwargs["prompt"].endswith("read report")
