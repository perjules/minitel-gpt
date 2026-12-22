"""Browse loaded feature results using the shared fixed-frame editor/view."""

from . import rose_terminal, terminal_display


def read(term, text, language="fr", *, reviewed=None, check=None, touch=None,
         echo=False, title="3615 IA / DOCUMENT", navigation_mode=False, park=False, qr=None):
    view = terminal_display.View(term, text, language, title=title, reviewed=reviewed, check=check)
    view.install()
    if qr is not None:
        # Local overlay only; an invalid URL pins a notice and never crashes.
        view.open_url(qr, label="Liste courses")
    try:
        return view.read(echo=echo, touch=touch, navigation_mode=navigation_mode, park=park)
    except rose_terminal.EchoUnavailable:
        # Leave the feature cleanly rather than crashing or guessing whether
        # hardware echo is still active. Secret journal input has its own guard.
        term.clear()
        term.line("Saisie indisponible. Reconnectez-vous.")
        return None, "sommaire"
