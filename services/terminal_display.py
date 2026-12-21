"""Small 40-column Videotex frame and loaded-result viewer.

Rows are one-based, excluding service row 00. No mixed/80-column mode or model
calls. The only mutable state is the loaded view, row cache and current input.
"""

import time
from contextlib import nullcontext
from dataclasses import dataclass

from . import (
    intelligence,
    io_limits,
    rose_terminal,
    terminal_commands,
    terminal_qr,
    videotex,
)


@dataclass(frozen=True)
class Geometry:
    columns: int = 40
    rows: int = 24
    content_first: int = 2
    content_rows: int = 18
    input_rows: int = 3

    def __post_init__(self):
        if not (8 <= self.columns <= 40 and self.rows == 24
                and self.content_first == 2 and self.content_rows >= 1
                and self.content_first + self.content_rows + self.input_rows + 1 == self.rows):
            raise ValueError("Invalid Videotex frame geometry")

    @property
    def width(self):
        # Never touch column 40: no automatic wrap or bottom-right rollover.
        return self.columns - 1

    @property
    def navigation_row(self):
        return self.content_first + self.content_rows

    @property
    def status_row(self):
        return self.navigation_row + 1

    @property
    def input_first(self):
        return self.status_row + 1

    def position(self, row, column=1):
        if not 1 <= row <= self.rows or not 1 <= column <= self.columns:
            raise ValueError("Cursor outside the usable screen")
        return bytes([0x1F, 0x40 + row, 0x40 + column])


STANDARD = Geometry()
NORMAL = b"\x0f\x1b\x4c\x1b\x49\x1b\x59\x1b\x5c\x1b\x47"
INVERSE = b"\x1b\x5d"
POSITIVE = b"\x1b\x5c"
INPUT_FOREGROUND = 2  # Inversion makes green the CRT gray paper.
INPUT_BACKGROUND = 7  # Inversion makes white the ink; C2 is its zone delimiter.


def encode_runs(text):
    """Encode display cells; compress ASCII runs, keep native G2 glyphs literal.

    REP's parameter counts additional copies (maximum 63). Runs of at least
    four save bytes; shorter runs remain literal. Never apply this to controls.
    """
    if any(not videotex.input_character(ord(char)) or (ord(char) > 0x7F and char not in videotex.GLYPHS) for char in text):
        raise ValueError("Unsupported display character")
    result = bytearray()
    start = 0
    data = text
    while start < len(data):
        if data[start] in videotex.GLYPHS:
            result.extend(videotex.GLYPHS[data[start]])
            start += 1
            continue
        end = start + 1
        while end < len(data) and data[end] == data[start]:
            end += 1
        count = end - start
        while count:
            size = min(count, 64)
            result.append(ord(data[start]))
            if size >= 4:
                result.extend((0x12, 0x40 + size - 1))
            else:
                result.extend([ord(data[start])] * (size - 1))
            count -= size
        start = end
    return bytes(result)


class PromptHistory:
    """Session-local ordinary chat prompts; recall never submits a request."""

    def __init__(self):
        self.items = []
        self.edited()

    def edited(self):
        self.index = None
        self.draft = ""

    def clear(self):
        self.items.clear()
        self.edited()

    def add(self, text):
        self.edited()
        if text and (not self.items or self.items[-1] != text):
            self.items.append(text)
            del self.items[:-20]

    def recall(self, draft):
        if not self.items:
            return None
        if self.index is None:
            self.draft = draft
            self.index = len(self.items) - 1
        else:
            self.index -= 1
        if self.index < 0:
            result = self.draft
            self.edited()
            return result
        return self.items[self.index]


class View:
    """Complete loaded text and display-only paging, independent of feature state."""

    def __init__(self, term, text, language="fr", *, title="3615 IA", reviewed=None, check=None, references=()):
        chat = rose_terminal.api()
        self.term, self.geometry, self.language = term, getattr(term, "geometry", STANDARD), language
        term.geometry = self.geometry
        self.title = chat.safe_display(title)
        heading = self.title.replace("\n", " ").replace("\t", " ")[:max(0, self.geometry.width - 8)]
        self.heading = f"*** {heading} ***".center(self.geometry.width)
        self.text = text
        lines = chat.wrap(chat.safe_display(text), self.geometry.columns)
        height = self.geometry.content_rows
        self.pages = [lines[i:i + height] for i in range(0, len(lines), height)] or [[""]]
        self.page = 0
        self.reviewed, self.check = reviewed, check
        self.seen = set()
        self.acknowledged = False
        self.cache = {}
        previous = getattr(term, "view", None)
        self.pending_input = list(previous.buffer) if previous is not None and previous.carry_input else []
        self.buffer = list(self.pending_input)
        self.carry_input = False
        self.notice = ""
        self.input_notice = None  # Optional pinned status for private editors.
        self.input_limit = io_limits.MAX_QUESTION_CHARS
        self.feature_navigation = False
        self.processing = False
        # Keep numbering exactly as rendered, independently of lossy screen text.
        self.references = tuple(dict(ref) for ref in references)
        self.qr = None
        self.graphics = False
        self.qr_notice = ""

    def active(self):
        if self.check is not None:
            self.check()

    def row(self, row, text, inverse=False, foreground=7, background=0):
        """Transmit only the changed span, including spaces that erase old text."""
        chat = rose_terminal.api()
        text = chat.safe_display(text).replace("\n", " ").replace("\t", " ")
        text = text[:self.geometry.width].ljust(self.geometry.width)
        previous = self.cache.get(row)
        if previous == (text, inverse, foreground, background):
            return
        left, right = 0, len(text)
        if previous is not None and previous[1:] == (inverse, foreground, background):
            old = previous[0]
            while left < right and old[left] == text[left]:
                left += 1
            while right > left and old[right - 1] == text[right - 1]:
                right -= 1
        changed_style = previous is None or previous[1:] != (inverse, foreground, background)
        attributes = (INVERSE if inverse else POSITIVE) + bytes([0x1B, 0x40 + foreground])
        if background and changed_style:
            # Preserve a C2 space delimiter. First fill dark gray with CAN, then
            # establish white paper (white ink under inversion); no white flash.
            if text[1] != " ":
                raise ValueError("Background zone needs a space at C2")
            self.term.w(self.geometry.position(row))
            self.term.w(attributes + b"\x1b\x50\x18")
            self.term.w(encode_runs(text[:1]))
            self.term.w(bytes([0x1B, 0x50 + background]) + b" ")
            self.term.w(encode_runs(text[2:right]))
        else:
            self.term.w(self.geometry.position(row, left + 1))
            self.term.w(attributes + bytes([0x1B, 0x50 + background]))
            if changed_style:
                self.term.w(b"\x18")
            self.term.w(encode_runs(text[left:right]))
        self.term.w(POSITIVE)
        self.cache[row] = (text, inverse, foreground, background)

    def install(self):
        self.active()
        previous = getattr(self.term, "view", None)
        if previous is None:
            self.term.clear()
            self._blank_cache()
        else:
            self.cache = dict(previous.cache)
            self.graphics = previous.graphics
            if previous.qr is not None and previous.qr.full_screen:
                self.cache.clear()  # Full-screen graphics also replaced the frame.
        self.term.w(NORMAL)
        self.term.view = self
        if previous is not None:
            if not previous.carry_input:
                self._erase_input()
            self._clear_content()
        self.draw()
        return self

    def replace_document(self, text):
        """Refresh a live document in place, retaining the editor and UART row cache."""
        if text == self.text:
            return
        self.text = text
        chat = rose_terminal.api()
        lines = chat.wrap(chat.safe_display(text), self.geometry.columns)
        height = self.geometry.content_rows
        self.pages = [lines[i:i + height] for i in range(0, len(lines), height)] or [[]]
        self.page = 0
        self.seen.clear()
        self.draw()

    def _blank_cache(self):
        self.cache = {row: (" " * self.geometry.width, False, 7, 0)
                      for row in range(1, self.geometry.rows + 1)}

    def draw(self):
        self.active()
        if self.qr is not None:
            if not self.graphics:
                self.graphics = True
                terminal_qr.draw(self.term, self.qr)
            if self.qr.full_screen:
                self.row(self.geometry.rows, "QR - RETOUR: reponse / autre: saisir")
                self.term.w(b"\x14")
            else:
                self._frame()
            self.active()
            return  # Graphics never acknowledge unseen document pages.
        self.row(1, self.heading)
        if self.processing:
            self._frame()
            self.active()
            return
        for offset in range(self.geometry.content_rows):
            page = self.pages[self.page]
            self.row(self.geometry.content_first + offset, page[offset] if offset < len(page) else "")
        self._frame()
        # Private lock/expiry validation must bracket every displayed page and
        # its review acknowledgement, including the last page.
        self.active()
        self.seen.add(self.page)
        if self.reviewed is not None and not self.acknowledged and len(self.seen) == len(self.pages):
            self.reviewed()
            self.acknowledged = True

    def _frame(self):
        """Restore chrome/input after FF without displaying or acknowledging a page."""
        self.row(1, self.heading)
        navigation = {"grades": "SUITE:note+ RETOUR:note-", "exit": "SUITE:page RETOUR:quitter",
                      "catalogue": "SUITE:catalogue RETOUR:quitter",
                      "zones": "SUITE:zone+ RETOUR:zone-"}.get(
            self.feature_navigation, "SUITE/RETOUR | LINK n:QR" if self.references else "SUITE:suiv RETOUR:prec")
        self.row(self.geometry.navigation_row, "QR | RETOUR: reponse / LINK n" if self.qr else
                 "Requete en cours..." if self.processing else
                 f"Page {self.page + 1}/{len(self.pages)} | {navigation}")
        self.status(self.notice)
        self.input()

    def status(self, text=""):
        self.notice = text
        if self.qr is not None and self.qr.full_screen:
            return
        fallback = "Commande + ENVOI / SOMMAIRE" if self.language == "fr" else "Command + ENVOI / SOMMAIRE"
        if self.input_notice is not None:
            self.row(self.geometry.status_row, text or fallback)
            return  # Private stop words and password/editor notices retain full width.
        width = self.geometry.width - 5
        label = text or fallback
        if len(label) > width:
            label = label[:width - 3] + "..."
        self.row(self.geometry.status_row, label.ljust(width + 1) + intelligence.indicator())

    def busy(self, message):
        """Accept input, show waiting status, then clear the previous answer."""
        self.active()
        self.close_qr(redraw=False)
        chat = rose_terminal.api()
        label = chat.safe_display(message).replace("\n", " ").replace("\t", " ")
        status_width = self.geometry.width if self.input_notice is not None else self.geometry.width - 5
        if len(label) > status_width:
            label = label[:status_width - 3] + "..."
        self.buffer.clear()
        self.pending_input.clear()
        self.carry_input = False
        self.processing = True
        self._erase_input()
        self.status(label.center(status_width))
        self.row(self.geometry.navigation_row, "Requete en cours...")
        self._clear_content()
        self.term.w(self.geometry.position(self.geometry.input_first, 3))
        self.active()

    def _erase_input(self):
        self.term.w(NORMAL + b"\x14")
        for row in reversed(range(self.geometry.input_first, self.geometry.rows + 1)):
            self._erase_row(row, 3)  # Keep C2 background delimiters intact on every input row.

    def _clear_content(self):
        """One transition for submission, replacement documents and loaded pages."""
        self.active()
        self.term.w(NORMAL + b"\x14")
        rows = range(self.geometry.content_first, self.geometry.navigation_row)
        if len(self.cache) != self.geometry.rows:
            # An uncertain cache requires recovery; ordinary page moves retain
            # the frame and input, regardless of the old answer's density.
            self.term.w(b"\x0c\x1e" + NORMAL + b"\x14")
            self._blank_cache()
            self._frame()
        else:
            for row in reversed(rows):
                self._erase_row(row, force=self.graphics)
        self.graphics = False
        self.active()

    def _erase_row(self, row, column=1, *, force=False):
        """Clear a row tail with validated CAN; cursor stays at its start.

        Rows are visited bottom-to-top by callers. CAN clears through physical
        C40 with the selected attributes and never causes a wrap.
        """
        old, inverse, foreground, background = self.cache.get(row, (" " * self.geometry.width, False, 7, 0))
        if not force and not old[column - 1:].strip():
            return
        self.term.w(self.geometry.position(row, column))
        self.term.w((INVERSE if inverse else POSITIVE) + bytes([0x1B, 0x40 + foreground, 0x1B, 0x50 + background]))
        self.term.w(b"\x18")
        self.term.w(POSITIVE)
        self.cache[row] = (old[:column - 1] + " " * (self.geometry.width - column + 1),
                           inverse, foreground, background)

    def input(self):
        if self.qr is not None and self.qr.full_screen:
            return
        text = "".join(self.buffer)
        # A three-row viewport, with one cell reserved for the cursor. Move in
        # chunks rather than repainting three rows for every long-input key.
        width = self.geometry.width - 2  # C1 prompt and persistent C2 zone delimiter.
        capacity = width * self.geometry.input_rows - 1
        start = len(text) // capacity * capacity
        visible = text[start:]
        for offset in range(self.geometry.input_rows):
            prefix = "> " if offset == 0 else "  "
            self.row(self.geometry.input_first + offset,
                     prefix + visible[offset * width:(offset + 1) * width],
                     inverse=True, foreground=INPUT_FOREGROUND, background=INPUT_BACKGROUND)
        if self.input_notice is not None:
            self.status(self.input_notice)
        elif start or len(text) >= capacity:
            self.status(f"Saisie {len(text)}/{self.input_limit} | CORRECTION / ANNUL")
        elif self.notice.startswith("Saisie "):
            self.status()
        self.term.w(self.geometry.position(self.geometry.input_first + len(visible) // width,
                                          len(visible) % width + 3))

    def move(self, step):
        if self.qr is not None:
            self.close_qr()
            return
        page = max(0, min(len(self.pages) - 1, self.page + step))
        if page == self.page:
            self.input()
            return
        self.page = page
        self._clear_content()
        self.draw()
        self.term.w(b"\x11")

    def open_link(self, number):
        """Local overlay; no AI call, refetch, history entry or page change."""
        self.active()
        try:
            if not 1 <= number <= len(self.references):
                raise ValueError("Source absente. Utilisez LINK n")
            url = self.references[number - 1].get("url")
        except ValueError as error:
            self.close_qr()
            self.status(str(error))
            self.input()
            return
        self.open_url(url, label=f"Source [{number}]")

    def open_url(self, url, *, label="Lien"):
        """Local QR overlay for an explicit URL; no fetch, no history change.

        An invalid or oversized URL leaves text and pages intact and only pins
        a status notice, so a misconfigured link can never crash the reader.
        """
        self.active()
        try:
            code = terminal_qr.make(url, self.geometry)
        except ValueError as error:
            self.close_qr()
            self.status(str(error))
            self.input()
            return
        self.close_qr(redraw=False)
        self.qr_notice = self.notice
        if code.full_screen:
            self.term.w(b"\x14\x0c\x1e" + NORMAL)
            self._blank_cache()
        else:
            self._clear_content()
        self.qr = code
        self.status(f"{label} - scannez le QR")
        self.draw()
        if not code.full_screen:
            self.term.w(b"\x11")

    def close_qr(self, *, redraw=True):
        if self.qr is None:
            return
        full_screen = self.qr.full_screen
        self.qr = None
        self.notice = self.qr_notice
        if full_screen:
            self.term.w(b"\x14\x0c\x1e" + NORMAL)
            self._blank_cache()
            self.graphics = False
        else:
            self._clear_content()
        if redraw:
            self.draw()
        else:
            self._frame()
        self.term.w(b"\x11")

    def read(self, *, allow_empty=False, calculator_mode=False, navigation_mode=False,
             touch=None, echo=False, recall=False, idle=None, park=False):
        """Own the editor only while receiving input; always restore echo on exit.

        echo=True is for the journal, whose outer password/session guard already
        keeps hardware echo disabled. It must not be re-enabled by an inner reader.
        park=True (conversation editor) re-arms the idle deadline instead of
        returning "timeout": draft, screen and history survive until SOMMAIRE.
        """
        context = nullcontext() if echo else rose_terminal.hidden_echo(self.term)
        with context:
            return self._read(allow_empty, calculator_mode, navigation_mode, touch, recall, idle, park)

    def _read(self, allow_empty, calculator_mode, navigation_mode, touch, recall, idle=None, park=False):
        chat = rose_terminal.api()
        self.feature_navigation = ("zones" if navigation_mode == "zones" else
                                   "grades" if navigation_mode else "exit" if calculator_mode else False)
        self.buffer, self.pending_input = self.pending_input, []
        self.carry_input = False
        overflow = False
        self.draw()
        if self.qr is None or not self.qr.full_screen:
            self.term.w(b"\x11")  # Input is ready; keep the caret inside its region.
        idle_deadline = time.monotonic() + chat.IDLE_TIMEOUT
        last_indicator = intelligence.indicator()
        while True:
            self.active()
            if idle is not None:
                idle()
            # Short keyboard polls let the UART owner refresh the wheel indicator.
            # The ADC worker must never write to the terminal itself.
            remaining = idle_deadline - time.monotonic()
            if self.check is None and remaining <= 0:
                if park:
                    idle_deadline = time.monotonic() + chat.IDLE_TIMEOUT
                    continue
                return None, "timeout"
            kind, code = self.term.read_key(
                0.2 if self.check is not None else min(0.2, remaining))
            self.active()
            shown = intelligence.indicator()
            if shown != last_indicator:
                last_indicator = shown
                if self.input_notice is None and not (self.qr is not None and self.qr.full_screen):
                    self.status(self.notice)
                    # Status painting moves the cursor; preserve an in-progress draft.
                    self.input()
            if kind == "timeout":
                if self.check is not None or park or time.monotonic() < idle_deadline:
                    continue
                return None, "timeout"
            idle_deadline = time.monotonic() + chat.IDLE_TIMEOUT
            if touch is not None:
                touch()
            if self.qr is not None and self.qr.full_screen:
                self.close_qr()
                if kind == "fn" and code in (chat.K_RETOUR, chat.K_SUITE, chat.K_ANNUL, chat.K_ENVOI):
                    continue
            submitted = (kind == "fn" and code == chat.K_ENVOI) or (
                kind == "char" and code in (chat.CR, chat.LF))
            if submitted:
                self.term.prompt_history.edited()
                if overflow:
                    self.buffer.clear()
                    overflow = False
                    self.input()
                    self.status("Saisie trop longue (2000 max). Recommencez.")
                elif self.buffer or allow_empty:
                    text = "".join(self.buffer)
                    local_prefix = text.startswith(":") and not getattr(getattr(self.term, "command_input", None), "pending", False)
                    word = text[1:].strip().upper() if local_prefix else ""
                    link = terminal_qr.command(text[1:]) if local_prefix else None
                    if link is not None:
                        self.buffer.clear()
                        self.input()
                        self.open_link(link)
                    elif not navigation_mode and word in ("SUIVANT", "SUITE", "PRECEDENT"):
                        self.buffer.clear()
                        self.move(-1 if word == "PRECEDENT" else 1)
                    else:
                        self.close_qr(redraw=False)
                        return text, "envoi"
                continue
            if kind == "fn":
                if code == chat.K_REPET:
                    if recall:
                        text = self.term.prompt_history.recall("".join(self.buffer))
                        if text is None:
                            self.status("Aucune requete precedente" if self.language == "fr" else "No previous prompt")
                        else:
                            self.buffer = list(text)
                            overflow = False
                        self.input()
                    continue
                if code == chat.K_SOMMAIRE:
                    return None, "sommaire"
                if code == chat.K_GUIDE:
                    return None, "guide"
                if code in (chat.K_SUITE, chat.K_RETOUR):
                    if self.qr is not None:
                        self.close_qr()
                        continue
                    if navigation_mode:
                        self.carry_input = navigation_mode != "zones"
                        return terminal_commands.Command("SUIVANT" if code == chat.K_SUITE else "PRECEDENT"), "envoi"
                    if code == chat.K_RETOUR and calculator_mode:
                        return terminal_commands.Command("RETOUR"), "envoi"
                    self.move(1 if code == chat.K_SUITE else -1)
                    continue
                if code == chat.K_ANNUL:
                    if self.qr is not None:
                        self.close_qr()
                        continue
                    self.term.prompt_history.edited()
                    self.buffer.clear()
                    overflow = False
                    self.input()
                    continue
            if (kind == "fn" and code == chat.K_CORR) or (
                kind == "char" and code in (chat.BS, 0x7F)):
                if self.buffer:
                    self.term.prompt_history.edited()
                    self.buffer.pop()
                    self.input()
            elif kind == "char" and videotex.input_character(code):
                if len(self.buffer) < io_limits.MAX_QUESTION_CHARS and not overflow:
                    self.term.prompt_history.edited()
                    self.buffer.append(chr(code))
                    self.input()
                else:
                    overflow = True
                    self.status("Saisie trop longue. ENVOI / ANNULATION")
