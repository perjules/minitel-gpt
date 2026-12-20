"""Authenticated VIBE application. Only this loop writes to the terminal."""

import json
import socket
import threading
import time
from pathlib import Path

from . import (
    config_store,
    intelligence,
    journal_terminal,
    rose_terminal,
    terminal_commands,
    terminal_display,
)

SOCKET = Path.home() / ".local/state/minitel-vibe/control.sock"
CASIER = "/var/lib/mainframe-maintenance/web/exchange/"
HELP = """VIBE / GUIDE

ENVOI   envoyer a Vibe
SUITE / RETOUR   parcourir
SOMMAIRE   verrouiller et sortir

:NOUVEAU   prochaine session
:SESSIONS puis :REPRENDRE numero
:ETAT   identifiant et modele initial
:REPONSE   dernier resultat
:ACTIVITE   resume des operations
:STOP   interrompre le travail
:CASIER   inserer le chemin du casier
:QUITTER   verrouiller

La molette choisit le modele au premier envoi. Quitter laisse le travail en cours."""
ACTIVE = ("running", "stopping")
STATES = {
    "running": "En cours",
    "stopping": "Arret demande",
    "finished": "Termine",
    "terminated": "Interrompu",
    "unknown": "Etat incertain. Verifier avant reprise",
    "launch_failed": "Demarrage impossible",
    "incomplete": "Resultat incomplet",
    "deadline": "Delai atteint",
    "turn_limit": "Limite de tours",
    "token_limit": "Limite de jetons",
    "price_limit": "Limite de cout",
    "length": "Reponse tronquee",
    "refusal": "Refus",
    "usage_error": "Arguments invalides",
    "config_error": "Configuration invalide",
    "infrastructure_failure": "Erreur Vibe ou fournisseur",
    "aborted": "Abandon",
}


class Locked(Exception):
    pass


class Guard:
    """Also implements the journal's private keyboard field protocol."""

    secret = True

    def __init__(self):
        self.lock = threading.Lock()
        self.touch()

    def touch(self):
        self.deadline = time.monotonic() + 900
        self.changed = True

    def check(self):
        if time.monotonic() >= self.deadline:
            raise Locked


class Client:
    def __init__(self, stream):
        self.stream = stream

    def call(self, op, **fields):
        self.stream.write(json.dumps(dict(op=op, **fields)).encode() + b"\n")
        self.stream.flush()
        line = self.stream.readline(1024 * 1024)
        if not line.endswith(b"\n"):
            raise OSError("VIBE disconnected")
        return json.loads(line)


def document(row, mode, alias, width, height):
    """Only activity summaries are live. A completed answer always starts on page one."""
    target = alias or "defaut Vibe"
    if mode == "help":
        return HELP
    if not row:
        return (
            "Nouvelle conversation\n\nModele au premier envoi\n"
            + target
            + "\n\nSaisissez votre demande.\nGUIDE pour les commandes."
        )
    state = row["state"]
    title = STATES.get(state, state)
    model = row["model"] or "defaut Vibe"
    events = list(row["events"].values())
    reported = row.get("reported_model", "inconnu")
    if mode == "status":
        return f"{title}\nModele initial : {model}\nDernier export : {reported}\nNouvelle session : {target}\nID Vibe : {row['sid'] or 'en attente'}\n\n{row['title']}"
    if mode == "events":
        return "\n".join(events) or "Aucune activite."
    if state in ACTIVE:
        elapsed = max(0, int(time.time()) - row["started"])
        head = [
            f"{title}  {elapsed // 60:02d}m{elapsed % 60:02d}s",
            ("Depart " + model)[:width],
            ":STOP   SOMMAIRE pour detacher",
            "",
        ]
        # Circular slots keep old lines stationary at 1200 baud.
        count = max(1, height - len(head))
        slots = [""] * count
        for i, line in enumerate(events):
            marker = ">" if i == len(events) - 1 else " "
            number = row.get("offset", 0) + i
            slots[number % count] = (
                marker + str(number + 1) + " " + rose_terminal.api().safe_display(line)
            )[:width]
        return "\n".join(head + slots)
    if row.get("reported_model"):
        title += " / " + reported
    if row.get("error"):
        title += " / " + row["error"]
    if row.get("warnings"):
        title += f" / {row['warnings']} avert."
    if state != "finished" and row["answer"]:
        title += "\nDernier texte disponible (partiel)"
    return title + "\n\n" + (row["answer"] or "Aucune reponse. :ETAT / :ACTIVITE")


def interact(term, language, guard, api):
    mode = "answer"
    menu = ""
    keys = []
    old_input = getattr(term, "command_input", None)
    commands = term.command_input = terminal_commands.InputMode()
    view = terminal_display.View(
        term, "", language, title="VIBE / OPERATEUR", check=guard.check
    ).install()
    due = 0
    snapshot = {}
    notice = ""

    def poll():
        nonlocal due, snapshot, mode, notice
        guard.check()
        if time.monotonic() < due:
            return
        due = time.monotonic() + 1
        before = snapshot.get("row") or {}
        update = api.call(
            "status", touch=guard.changed, seen=[before.get("run"), before.get("state")]
        )
        if not update.get("unchanged"):
            snapshot = update
        guard.changed = False
        row = snapshot["row"] or {}
        if before.get("state") in ACTIVE and row.get("state") not in ACTIVE:
            mode = "answer"
            notice = "Reponse disponible"
        alias = intelligence.vibe_aliases()[str(intelligence.controller.level)]
        body = (
            menu
            if mode == "menu"
            else document(
                row, mode, alias, view.geometry.width, view.geometry.content_rows
            )
        )
        view.replace_document(body)
        status = notice or (
            "Envoi apres la fin / :STOP"
            if row.get("state") in ACTIVE
            else "GUIDE / molette: nouvelle session"
        )
        if view.notice != status:
            view.status(status)
            view.input()

    try:
        while True:
            poll()
            text, action = view.read(echo=True, touch=guard.touch, idle=poll)
            if action in ("sommaire", "timeout"):
                return action
            if action == "guide":
                mode = "help"
                commands.reset()
                view.pending_input = list(view.buffer)
                due = 0
                continue
            kind, value = commands.submit(text or "")
            row = snapshot.get("row") or {}
            expected = {
                "selected": snapshot["selected"],
                "run": row.get("run", ""),
                "touch": True,
            }
            notice = ""
            due = 0
            if kind in ("prompt", "empty"):
                notice = (
                    "COMMANDE : prochaine saisie"
                    if commands.pending
                    else "Commande vide"
                )
                continue
            if kind == "chat":
                if row.get("state") in ACTIVE:
                    view.pending_input = list(value)
                    notice = "Brouillon garde. Attendre ou :STOP"
                    continue
                alias = intelligence.vibe_aliases()[str(intelligence.controller.level)]
                result = api.call("submit", prompt=value, model=alias, **expected)
                notice = result.get("error", "")
                if notice:
                    view.pending_input = list(value)
                mode = "answer"
                continue
            word, _, arg = value.upper().partition(" ")
            if word in ("QUITTER", "SOMMAIRE", "LOGOUT"):
                return "logout" if word == "LOGOUT" else "sommaire"
            if word in ("AIDE", "ETAT", "ACTIVITE", "REPONSE"):
                mode = {
                    "AIDE": "help",
                    "ETAT": "status",
                    "ACTIVITE": "events",
                    "REPONSE": "answer",
                }[word]
            elif word in ("SUITE", "SUIVANT", "PRECEDENT"):
                view.move(-1 if word == "PRECEDENT" else 1)
            elif word == "CASIER":
                view.pending_input = list(
                    "Casier " + CASIER + " (rapports partages en mode 0660). "
                )
                notice = "Completer puis ENVOI"
            elif word == "SESSIONS":
                entries = api.call("sessions", touch=True)["sessions"]
                keys = [item[0] for item in entries]
                menu = ":REPRENDRE numero\n\n" + "\n".join(
                    f"{i} {title} ({model or 'defaut'})"
                    for i, (_, title, model) in enumerate(entries, 1)
                )
                mode = "menu"
            elif word in ("NOUVEAU", "STOP", "REPRENDRE"):
                key = ""
                if word == "REPRENDRE":
                    if not arg.isdecimal() or not 1 <= int(arg) <= len(keys):
                        notice = "Voir :SESSIONS puis :REPRENDRE n"
                        continue
                    key = keys[int(arg) - 1]
                result = api.call(
                    {"NOUVEAU": "new", "STOP": "stop", "REPRENDRE": "select"}[word],
                    key=key,
                    **expected,
                )
                notice = result.get("error", "")
                mode = "answer"
            else:
                notice = "Commande inconnue. GUIDE"
    finally:
        term.command_input = old_input


def run(term, language):
    """Fail closed on routing or transport loss. No fallback to a public editor."""
    guard = Guard()
    term.prompt_history.clear()
    try:
        with rose_terminal.hidden_echo(term):
            try:
                term.clear()
                term.line("VIBE / ACCES OPERATEUR")
                term.line("Mot de passe (saisie invisible)")
                term.line("SOMMAIRE pour quitter")
                password, action = journal_terminal.read_field(term, guard)
                if action != "submit":
                    return "sommaire"
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.settimeout(3)
                    sock.connect(str(SOCKET))
                    with sock.makefile("rwb") as stream:
                        api = Client(stream)
                        accepted = api.call("login", password=password)["ok"]
                        del password
                        term.s.reset_input_buffer()
                        if not accepted:
                            return "VIBE verrouille. Reessayez plus tard."
                        guard.touch()
                        return interact(term, language, guard, api)
            finally:
                term.view = None
                term.prompt_history.clear()
                term.clear()
                term.s.reset_input_buffer()
    except Locked:
        return "timeout"
    except (
        rose_terminal.EchoUnavailable,
        OSError,
        ValueError,
        KeyError,
        config_store.StorageFailure,
    ):
        return "VIBE verrouille ou indisponible. Verifiez :ETAT apres reconnexion."
