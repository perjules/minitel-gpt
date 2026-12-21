# Recipe register & household shopping list

Household recipes and one shared shopping list live in dedicated SQLite tables
inside the existing `users.sqlite3` (under `MINITEL_MEMORY_DIR`). There is no new
service, dependency, account or hosted store. The terminal is the product; the
`/courses` web page is a phone-friendly mirror of the same list over the tailnet.

## What is stored

Schema **3 → 4** adds two tables, additively:

- `recipes(id, owner_user_id, title, servings, ingredients_json, material_json,
  steps_json, sources_json, created_at, updated_at, status)`. Each recipe is
  tagged with the stable numeric user ID of the profile that saved it.
  Ingredients are `{"name", "amount", "unit", "note"}` entries; `amount: null`
  marks free text. Material is `{"name", "note"}`. Steps are an ordered list of
  strings. Sources are `{"title", "url"}` (url optional).
- `shopping_items(id, label, quantity, note, added_by, added_at, checked_by,
  checked_at, cleared_at)`. An item is **open** while `cleared_at IS NULL` and
  **to buy** while `checked_at` is also NULL.

Timestamps use the same ISO-UTC `conversation_store.stamp()` style as the
session archive. Ownership checks compare `owner_user_id` to the current user ID.

## Household sharing model

Every profile can read every recipe. Only the saver (owner) — or an admin at the
data layer — can edit or soft-delete a recipe (`status='deleted'`). The shopping
list is fully shared: any profile can add, check, remove or clear. Deleting a
profile cascades its recipes (`ON DELETE CASCADE`); shopping items it added keep
`added_by` as NULL (`ON DELETE SET NULL`).

## Bounded model role

The register, quantity scaling, step navigation, the shopping list and all
permissions are deterministic Python. The model is a bounded adapter only, called
through exactly one deadline-bounded request per operation (the
`services/gmail_mail.py` / `calculator.generate_scene` style):

- `recipes.Model.extract(text, language, deadline)` — one structured-JSON call
  that turns a chat answer into `{title, servings, ingredients[], material[],
  steps[], sources[]}`. Python validates strictly: unknown keys rejected, amounts
  numeric or null, steps non-empty strings, and at least one ingredient or step
  (otherwise no proposal).
- `recipes.Model.chef(question, recipe, working_copy, step_index, language,
  deadline)` — one call returning either a free-text walk-through answer (capped
  at ~800 characters) or, for a substitution request, `{substitutions:
  [{index, name, amount, unit, note}], explanation}` with strict validation.

The model never writes anything. Python writes only after an explicit literal
`OUI`. When a call fails or times out, extraction degrades to no proposal and the
chef answers "Chef indisponible."; browsing, scaling, the shopping list and the
web checklist keep working offline.

## Quantity scaling

`:POUR k` scales a recipe into a **working copy** (the stored row is never
mutated). The factor is the exact fraction `k / servings`. Amounts render as nice
fractions for exact halves/thirds/quarters (`½ ⅓ ⅔ ¼ ¾`), otherwise rounded to
one decimal place (two for tiny values). `amount: null` ingredients pass through
unchanged and are shown with a `(quantite libre)` note. Pure Python
(`fractions.Fraction`), no new dependency.

Substitutions proposed by the chef are shown compactly; `OUI` applies them to the
working copy only, `NON` discards them. `:ENREGISTRER` saves the working copy as
a **new** recipe owned by the current user, noting it was adapted from the
original. `:ACHETER` lists the (scaled) ingredients and, after `OUI`, adds them
to the shopping list.

## Terminal consoles

- `:RECETTES` — numbered list (title, servings, saver, updated date).
- `:RECETTE n` — opens a recipe at `ETAPE k/N`. `SUITE`/`RETOUR` navigate steps;
  `:INGREDIENTS` / `:MATERIEL` show paged views; `:POUR k` scales; typed text is
  a question to the chef; `remplace X par Y` or `:REMPLACE ...` asks for a
  substitution; `:ENREGISTRER` saves; `:ACHETER` bridges to the list;
  `:QUITTER`/SOMMAIRE exits (discarding an unsaved working copy with a notice).
- `:COURSES` — the shared list: `AJOUTE <texte>` adds, a number toggles
  bought/unbought, `<n> SUPPRIME` removes, `VIDER` clears the batch after `OUI`.

Recipe commands and recipe intent are dispatched **before** the memory console in
`services/terminal_commands.py` (the way `:SESSIONS`/`:REPRENDRE` are placed), and
an open recipe/shopping console captures bare input (OUI/NON, chef questions)
before memory routing or the ordinary model in `services/minitel_chatgpt.py`.

## Chat save harness

After an ordinary assistant answer, if the question or the answer contains recipe
keywords (a deterministic French/English gate: `recette`, `recipe`,
`ingredients`, `cuisson`, `four`), the loop attaches at most one
`recipe_proposal` — a compact preview obtained via one bounded `extract()` call —
and asks `ENREGISTRER CETTE RECETTE ? OUI/NON`. `OUI` inserts the recipe with the
current user as owner; `NON` continues. A failed extraction degrades to no
proposal. Bare `recette` chat is deliberately **not** treated as an explicit
memory request (`memory_session.explicit_request` no longer matches it), while
`ENREGISTRE cette recette` still reaches memory when no proposal is pending.

## Archive and learning

Recipe-console exchanges and proposal/save events are recorded on the dedicated
`recipe` channel (added to `conversation_store.CHANNELS`). Automatic learning only
ever applies to role `user` on channel `chat`, so recipe content never enters
learning. The `:ACHETER` bridge records a short event too.

## Web endpoint

`GET /courses` renders the open list (to-buy and already-bought sections, plain
HTML forms, mobile viewport, no JS frameworks). `POST /courses/add`,
`POST /courses/toggle/<id>` and `POST /courses/clear` mutate the same SQLite list.
The route lives in the existing `admin_ui` Flask app — no new listener, no new
dependency, no public exposure; the app's existing binding and tailnet fronting
are untouched. It does **not** require the admin login and relies on the tailnet
boundary by default. Because the global CSRF hook skips anonymous sessions, the
route enforces its own session-bound CSRF token per the app's existing pattern.
When `MINITEL_COURSES_PIN` is set, a lightweight cookie session gates the page
behind that PIN (form on the same route); unset means no gate. Item labels are
HTML-escaped. Maintenance shows the recipe count and open shopping count on the
Services card.

## Migration and recovery

Before upgrading an existing memory database, a private full SQLite backup is
created at `users.before-v4.sqlite3`, without overwriting an earlier backup; a
backup failure aborts the migration. The additive migration is transactional:
any failure rolls back with no partial state and the schema stays at 3. Fresh
databases start at schema 4 and create no backup. Older code limited to schema 3
refuses schema 4; code rollback does not downgrade data. Follow
[RUNTIME.md](RUNTIME.md): stop both services, preserve the data directory and
SQLite sidecars, and restore a verified compatible backup with compatible code.
Do not drop the new tables on a live installation.

## Validation

Offline tests use synthetic profiles, temporary databases and mocked models
(`tests/test_recipes.py`, `tests/test_shopping.py`). They cover the schema 3→4
migration/backup/abort/idempotence, CRUD and ownership, scaling arithmetic,
extraction and substitution validation, the console walk-through, routing
precedence, the chat proposal harness, shopping semantics, and the `/courses`
route (CSRF, optional PIN, no admin login). Run all checks in
[TESTING.md](TESTING.md). Physical Pi/Minitel validation remains separate: save a
recipe from chat, walk the steps, `:POUR 6`, ask for a substitution, `:ACHETER` →
`:COURSES`, open `/courses` on a phone over the tailnet, confirm the Maintenance
counts, and confirm no recipe text enters automatic learning.

## Déploiement — 21 décembre 2026

- Branche source : `develop`, cible déployée
  `4b21bf720796d4181115bf43331486bc783da1bd` (PR #11 fusionnée).
- Révision précédemment déployée :
  `86aeb1dc860b82a82063b5cd15e05d4c08d5ff97` (active avant mise à jour, conservée
  comme cible de rollback).
- Mise à jour déclenchée depuis la console admin (Maintenance → Mise à jour) ;
  `deployment.json` passé à `phase: "ready"` sur `4b21bf7…` ; `runtime.json` :
  active `4b21bf7…`, previous `86aeb1dc…`.
- Migration schéma 3→4 observée automatiquement au premier accès à la base :
  `memory_schema.version = 4`, tables `recipes` et `shopping_items` présentes,
  sauvegarde `users.before-v4.sqlite3` créée (0600, sans écraser l'ancien).
- Vérifications : `GET /courses` → 200 (`MINITEL_COURSES_PIN` non défini, page
  ouverte sur le tailnet comme la console admin), `minitel-chatgpt` et `admin-ui`
  actifs.
- Suite hors-ligne re-jouée sur ce SHA depuis le Pi : 1953 tests passent ; les 20
  échecs `test_real_power_dispatch_*` sont un artefact de l'hôte (détection de
  `/var/lib/minitel-gpt/runtime.json` sur le mainframe) — la suite est verte
  (1967 tests) hors Pi sur ce même SHA.
- Rollback : `sudo /usr/local/sbin/minitel-runtime rollback` (cible `86aeb1dc…`) ;
  ne rétrograde pas les données ni le schéma 4.
- Validation physique Minitel, téléphone tailnet et qualité modèle réel : différée
  au propriétaire (voir Validation ci-dessus).
