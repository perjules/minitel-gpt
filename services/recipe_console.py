"""Terminal consoles for the recipe register and the household shopping list.

Interaction follows the Christmas-list console: numbered items, SUITE/RETOUR
navigation, ENVOI submits, and literal OUI/NON for confirmations. All writes are
deterministic Python; the model only extracts recipes and answers chef questions
through the bounded adapters in services/recipes.py. Console exchanges are
archived on the dedicated "recipe" channel, which never enters automatic
learning.
"""

import re
import time

try:
    from . import persistent_memory as memory
    from . import recipes as register
    from . import shopping
except ImportError:
    import persistent_memory as memory
    import recipes as register
    import shopping

HELP_LIST = ":RECETTE n ouvrir / :COURSES liste / :QUITTER"
HELP_DETAIL = (
    "SUITE/RETOUR : etape\n:INGREDIENTS / :MATERIEL : listes\n:ETAPE : retour aux etapes\n"
    ":POUR k : echelle\n:REMPLACE x par y : chef\n:ENREGISTRER / :ACHETER\n:QUITTER : sortir"
)
HELP_COURSES = (
    "AJOUTE <texte> : ajouter\nnumero : coche/decocher\n"
    "<n> SUPPRIME : retirer\nVIDER : vider (OUI)\n:QR : code pour le telephone\n:QUITTER : sortir"
)


def command(text):
    """Top-level console command (colon already stripped): RECETTES / RECETTE n / COURSES."""
    word = " ".join(str(text).strip().upper().split())
    if word in {"RECETTES", "COURSES"}:
        return word
    if re.fullmatch(r"RECETTE\s+\d+", word):
        return word
    return None


def active(owner):
    """The live console session on this memory session, or None."""
    current = getattr(owner, "recipes", None)
    return current if isinstance(current, Session) and current.mode else None


def nav_active(owner):
    """True when the console is showing a single recipe step (SUITE/RETOUR navigate)."""
    current = getattr(owner, "recipes", None)
    return bool(isinstance(current, Session) and current.mode == "detail" and current.view == "step")


def route(owner, text, *, settings=None, timeout=25, colon=False):
    """Shared UART/browser entry point; callers gate on command()/active()."""
    current = getattr(owner, "recipes", None)
    if not isinstance(current, Session):
        current = owner.recipes = Session(owner, register.Model(settings))
    return current.handle(text, timeout, colon=colon)


def _archive(owner, role, text):
    """Record a console exchange on the recipe channel (never learned)."""
    journal = getattr(owner, "journal", None)
    if journal is None:
        return
    try:
        journal.append(role, text, "recipe")
    except memory.MemoryProblem:
        pass


def save_proposal(owner, recipe):
    """Insert an extracted recipe for the current user; record a recipe-channel event.

    Called by the terminal loop after an explicit OUI on a chat proposal. The
    model never writes; this deterministic Python write is the only persistence.
    """
    store = getattr(owner, "store", None) or memory.MemoryStore(owner.registry.root)
    recipe_id = register.insert_recipe(store, owner.user.id, recipe)
    _archive(owner, "event", "Recette enregistree: " + recipe_id)
    return recipe_id


def open_detail(owner, recipe, *, working=None, dirty=False, notice="", settings=None):
    """Bridge a chat extraction into the console, detail mode at ETAPE 1/N.

    `recipe` is the stored row (None for an unsaved extraction) and `working`
    the working copy on display. The console then captures bare input like any
    :RECETTE n walk-through, so :ENREGISTRER can save an unsaved copy later.
    """
    current = getattr(owner, "recipes", None)
    if not isinstance(current, Session):
        current = owner.recipes = Session(owner, register.Model(settings))
    current.mode = "detail"
    current.recipe = recipe
    current.working = working
    current.step = 0
    current.dirty = dirty
    current.pending = None
    current.view = "step"
    current.recipes = []
    return current._step_display(notice)


def open_saved(owner, recipe_id, *, settings=None):
    """Open a just-saved recipe in the console, or None if it cannot be read back."""
    store = getattr(owner, "store", None) or memory.MemoryStore(owner.registry.root)
    recipe = register.get_recipe(store, recipe_id)
    if recipe is None:
        return None
    return open_detail(owner, recipe, settings=settings)


def _result(display, *, nav=False, courses=False, qr=None):
    mark = {"display": display, "turn": None, "recipe": True}
    if courses:
        mark = {"display": display, "turn": None, "shopping": True}
    if nav:
        mark["recipe_nav"] = True
    if qr:
        mark["qr"] = qr
    return mark


class Session:
    """One terminal console session: recipe list, recipe walk-through, courses."""

    def __init__(self, owner, model=None):
        self.owner = owner
        self.store = getattr(owner, "store", None) or memory.MemoryStore(owner.registry.root)
        self.model = model or register.Model()
        self.mode = None  # None | "list" | "detail" | "courses"
        self.recipes = []
        self.recipe = None
        self.working = None
        self.step = 0
        self.dirty = False
        self.pending = None
        self.view = None  # "step" | "ingredients" | "material"

    # ── display helpers ──────────────────────────────────────────────
    def _user_id(self):
        return self.owner.user.id

    def _list_display(self, notice=""):
        self.recipes = register.list_recipes(self.store)
        lines = [notice] if notice else []
        lines.append("RECETTES DU FOYER\n")
        if not self.recipes:
            lines.append("(Aucune recette enregistree)")
        for index, recipe in enumerate(self.recipes, 1):
            servings = f"{recipe['servings']} parts" if recipe.get("servings") else "parts ?"
            updated = (recipe.get("updated_at") or "")[:10]
            lines.append(f"{index}. {recipe['title']} ({servings}) - {recipe['owner_name']} - {updated}")
        lines.append("")
        lines.append(HELP_LIST)
        return _result("\n".join(lines))

    def _step_display(self, notice=""):
        recipe = self.working or self.recipe
        steps = recipe["steps"]
        total = len(steps)
        self.step = max(0, min(self.step, total - 1)) if total else 0
        lines = [notice] if notice else []
        lines.append(f"{recipe['title']}" + (f" - {recipe['servings']} parts" if recipe.get("servings") else ""))
        if total:
            lines.append(f"ETAPE {self.step + 1}/{total}")
            lines.append(steps[self.step])
        else:
            lines.append("(Aucune etape)")
        lines.append("")
        lines.append(HELP_DETAIL)
        return _result("\n".join(lines), nav=True)

    def _ingredients_display(self):
        recipe = self.working or self.recipe
        lines = [f"INGREDIENTS - {recipe['title']}", ""]
        for item in recipe["ingredients"]:
            lines.append("- " + register.format_ingredient(item))
        if not recipe["ingredients"]:
            lines.append("(Aucun ingredient)")
        lines.append("")
        lines.append(":ETAPE : retour aux etapes / :QUITTER : sortir")
        return _result("\n".join(lines))

    def _material_display(self):
        recipe = self.working or self.recipe
        lines = [f"MATERIEL - {recipe['title']}", ""]
        for item in recipe["material"]:
            line = "- " + item["name"]
            if item.get("note"):
                line += " - " + item["note"]
            lines.append(line)
        if not recipe["material"]:
            lines.append("(Aucun materiel)")
        lines.append("")
        lines.append(":ETAPE : retour aux etapes / :QUITTER : sortir")
        return _result("\n".join(lines))

    def _courses_display(self, notice="", qr=None):
        rows = shopping.items(self.store)
        lines = [notice] if notice else []
        lines.append("LISTE DE COURSES\n")
        if not rows:
            lines.append("(Liste vide)")
        for index, row in enumerate(rows, 1):
            checked = "[X]" if row["checked_at"] else "[ ]"
            quantity = f" {row['quantity']}" if row.get("quantity") else ""
            lines.append(f"{index}. {checked} {row['label']}{quantity}")
        lines.append("")
        lines.append(HELP_COURSES)
        return _result("\n".join(lines), courses=True, qr=qr)

    def _show_qr(self):
        """:QR — show the tailnet web mirror of the list as a scannable code."""
        url = shopping.courses_url()
        if url is None:
            return self._courses_display("QR indisponible : URL non configuree (MINITEL_COURSES_URL).")
        return self._courses_display("Scannez le QR pour ouvrir la liste sur le telephone.", qr=url)

    # ── detail actions ───────────────────────────────────────────────
    def _open_recipe(self, number):
        if not self.recipes:
            self.recipes = register.list_recipes(self.store)
        if not 1 <= number <= len(self.recipes):
            return self._list_display("Numero de recette inconnu.")
        self.recipe = self.recipes[number - 1]
        self.working = None
        self.step = 0
        self.dirty = False
        self.pending = None
        self.view = "step"
        self.mode = "detail"
        return self._step_display()

    def _current_recipe(self):
        return self.working or self.recipe

    def _step(self, delta):
        if self.mode != "detail":
            return self._list_display()
        self.view = "step"
        self.step += delta
        return self._step_display()

    def _scale(self, argument):
        try:
            target = int(argument)
        except (TypeError, ValueError):
            return self._step_display("Usage : :POUR k (nombre de parts).")
        try:
            self.working = register.scale_recipe(self._current_recipe(), target)
        except memory.MemoryProblem as error:
            return self._step_display(str(error))
        self.dirty = True
        self.view = "step"
        return self._step_display(f"Echelle : {target} parts.")

    def _ask_chef(self, question, timeout):
        deadline = time.monotonic() + timeout
        current = self._current_recipe()
        try:
            answer = self.model.chef(question, current, current, self.step, "fr", deadline)
        except memory.MemoryProblem as error:
            return self._step_display(str(error))
        if isinstance(answer, dict):
            self.pending = {"kind": "substitution", "proposal": answer}
            lines = ["SUBSTITUTION PROPOSEE", ""]
            for sub in answer["substitutions"]:
                lines.append("- " + register.format_ingredient(sub))
            lines.append(answer["explanation"])
            lines.append("")
            lines.append("OUI : appliquer / NON : ignorer")
            return self._step_display("\n".join(lines))
        return self._step_display(answer)

    def _confirm(self, answer):
        pending = self.pending
        self.pending = None
        if pending is None:
            return None
        kind = pending["kind"]
        if answer != "OUI":
            return self._step_display("Annule.") if self.mode == "detail" else self._courses_display("Annule.")
        if kind == "substitution":
            if self.working is None:
                self.working = register.recipe_fields(self.recipe)
                self.working["ingredients"] = [dict(i) for i in self.recipe["ingredients"]]
            for sub in pending["proposal"]["substitutions"]:
                try:
                    register.apply_substitution(self.working, sub)
                except memory.MemoryProblem as error:
                    return self._step_display(str(error))
            self.dirty = True
            return self._step_display("Substitution appliquee (copie de travail).")
        if kind == "achater":
            added = 0
            for item in self._current_recipe()["ingredients"]:
                try:
                    shopping.add(self.store, item["name"],
                                 register.format_amount(item["amount"]) if item.get("amount") is not None else None,
                                 item.get("note"), self._user_id())
                    added += 1
                except memory.MemoryProblem:
                    break
            _archive(self.owner, "event", f"Achats ajoutes: {added}")
            return self._step_display(f"{added} ingredient(s) ajoutes aux courses.")
        if kind == "vider":
            count = shopping.clear(self.store, self._user_id())
            return self._courses_display(f"Liste videe ({count} article(s)).")
        return None

    def _save(self):
        recipe = register.recipe_fields(self._current_recipe())
        if self.recipe and self.working is not None:
            recipe["sources"] = list(recipe["sources"]) + [
                {"title": "Adaptee de " + self.recipe["title"], "url": None}]
        try:
            recipe_id = register.insert_recipe(self.store, self._user_id(), recipe)
        except (memory.MemoryProblem, ValueError) as error:
            return self._step_display("Enregistrement impossible: " + str(error))
        self.dirty = False
        _archive(self.owner, "event", f"Recette enregistree: {recipe_id}")
        return self._step_display("Recette enregistree dans le registre.")

    def _quit(self):
        notice = ""
        if self.mode == "detail" and self.dirty:
            notice = "Copie de travail non enregistree abandonnee. "
        self.mode = None
        self.recipe = self.working = None
        self.pending = None
        self.dirty = False
        return _result(notice + "Console fermee. Retour a la conversation.")

    # ── main dispatcher ──────────────────────────────────────────────
    def handle(self, text, timeout=25, *, colon=False):
        try:
            self.owner.active()
        except memory.MemoryProblem as error:
            return _result(str(error))
        word = " ".join(str(text).strip().split())
        upper = word.upper()
        opened = command(word)

        # Literal OUI/NON answers a pending confirmation (bare input only).
        if self.pending and not colon and upper in {"OUI", "NON"}:
            return self._confirm(upper)

        if upper in {"QUITTER", "Q", "RETOUR CONSOLE"} and self.mode:
            return self._quit()
        if upper in {"AIDE", "GUIDE", "HELP"} and self.mode:
            return self._refresh()
        if upper == "QR" and colon and self.mode == "courses":
            return self._show_qr()

        # Top-level opening commands.
        if opened == "RECETTES":
            self.mode = "list"
            self.pending = None
            return self._list_display()
        if opened == "COURSES":
            self.mode = "courses"
            self.pending = None
            return self._courses_display()
        if opened and opened.startswith("RECETTE "):
            self.mode = "list"
            return self._open_recipe(int(opened.split()[1]))

        if self.mode == "list":
            if upper.isdigit():
                return self._open_recipe(int(upper))
            return self._list_display("Utilisez :RECETTE n ou :QUITTER.")

        if self.mode == "courses":
            return self._handle_courses(word, upper)

        if self.mode == "detail":
            return self._handle_detail(word, upper, timeout, colon=colon)

        return _result("Commande inconnue. Utilisez :AIDE.")

    def _refresh(self):
        if self.mode == "list":
            return self._list_display()
        if self.mode == "courses":
            return self._courses_display()
        if self.mode == "detail":
            if self.view == "ingredients":
                return self._ingredients_display()
            if self.view == "material":
                return self._material_display()
            return self._step_display()
        return _result("Commande inconnue. Utilisez :AIDE.")

    def _handle_courses(self, word, upper):
        if upper.startswith(("AJOUTE ", "AJOUTER ")):
            label = word.split(" ", 1)[1].strip()
            try:
                shopping.add(self.store, label, None, None, self._user_id())
            except memory.MemoryProblem as error:
                return self._courses_display(str(error))
            return self._courses_display("Ajoute.")
        if upper == "VIDER":
            self.pending = {"kind": "vider"}
            return self._courses_display("VIDER toute la liste ? OUI/NON")
        match = re.fullmatch(r"(\d+)\s+SUPPRIME", upper)
        if match:
            return self._courses_remove(int(match.group(1)))
        if upper.isdigit():
            return self._courses_toggle(int(upper))
        return self._courses_display("Utilisez AJOUTE, un numero, <n> SUPPRIME ou VIDER.")

    def _courses_toggle(self, number):
        rows = shopping.items(self.store)
        if not 1 <= number <= len(rows):
            return self._courses_display("Numero d'article inconnu.")
        shopping.toggle(self.store, rows[number - 1]["id"], self._user_id())
        return self._courses_display()

    def _courses_remove(self, number):
        rows = shopping.items(self.store)
        if not 1 <= number <= len(rows):
            return self._courses_display("Numero d'article inconnu.")
        shopping.remove(self.store, rows[number - 1]["id"])
        return self._courses_display("Article retire.")

    def _handle_detail(self, word, upper, timeout, *, colon=False):
        if upper in {"SUITE", "SUIVANT"}:
            if self.view in {"ingredients", "material"}:
                # Bare SUITE/RETOUR on a list view returns to the instructions
                # at the same step instead of skipping one; paging stays with
                # the SUITE/RETOUR keys and :SUITE/:PRECEDENT on the document.
                self.view = "step"
                return self._step_display()
            return self._step(1)
        if upper in {"RETOUR", "PRECEDENT"}:
            if self.view in {"ingredients", "material"}:
                self.view = "step"
                return self._step_display()
            return self._step(-1)
        if upper.startswith("REMPLACE "):
            return self._ask_chef(word, timeout)
        if colon:
            if upper in {"ETAPE", "ETAPES"}:
                self.view = "step"
                return self._step_display()
            if upper == "INGREDIENTS":
                self.view = "ingredients"
                return self._ingredients_display()
            if upper == "MATERIEL":
                self.view = "material"
                return self._material_display()
            if upper.startswith("POUR "):
                return self._scale(word.split(" ", 1)[1])
            if upper == "ENREGISTRER":
                return self._save()
            if upper == "ACHETER":
                self.pending = {"kind": "achater"}
                return self._step_display("Ajouter les ingredients aux courses ? OUI/NON")
            return self._step_display("Commande inconnue. " + HELP_DETAIL)
        # Bare text in the walk-through is a question to the chef.
        if upper in {"OUI", "NON"}:
            return self._step_display("Aucune confirmation en attente.")
        return self._ask_chef(word, timeout)
