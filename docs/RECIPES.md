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
  Code fences are stripped before parsing; a dict with a usable `answer`/`text`
  `/response` string is treated as the free-text answer; a JSON list, a
  substitution object with extra keys (strict two-key validation kept
  deliberately) or any output that still looks like JSON degrades to the fixed
  "Chef indisponible." message — raw model output never reaches the CRT.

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
  `:INGREDIENTS` / `:MATERIEL` show paged views (the SUITE/RETOUR keys and
  `:SUITE`/`:PRECEDENT` still page long lists); `:ETAPE` (alias `:ETAPES`)
  returns to the instructions at the SAME step, and bare `SUITE`/`RETOUR` typed
  on a list view also return to the step view without moving the index;
  `:POUR k` scales; typed text is a question to the chef; `remplace X par Y`
  or `:REMPLACE ...` asks for a substitution; `:ENREGISTRER` saves; `:ACHETER`
  bridges to the list; `:QUITTER`/SOMMAIRE exits (discarding an unsaved working
  copy with a notice).
- `:COURSES` — the shared list: `AJOUTE <texte>` adds, a number toggles
  bought/unbought, `<n> SUPPRIME` removes, `VIDER` clears the batch after `OUI`,
  `:QR` shows a scannable QR code of the tailnet web mirror (see below).

Recipe and shopping console documents **park** the idle deadline like the
conversation editor: leaving the terminal parked on a recipe screen re-arms the
5-minute deadline instead of dropping the session, and the console position
(mode, recipe, step, view, pending) survives the pause. SOMMAIRE, LOGOUT and a
disconnect still end everything; pre-conversation screens (profile/language
pick, memory unlock, power-on wake) and the private journal keep the strict
timeout.

Recipe commands and recipe intent are dispatched **before** the memory console in
`services/terminal_commands.py` (the way `:SESSIONS`/`:REPRENDRE` are placed), and
an open recipe/shopping console captures bare input (OUI/NON, chef questions)
before memory routing or the ordinary model in `services/minitel_chatgpt.py`.

## Chat save harness

After an ordinary assistant answer, if the question or the answer contains recipe
keywords (a deterministic French/English gate: `recette`, `recipe`,
`ingredients`, `cuisson`, `au/du four` — bare English "four" is excluded so
ordinary chat never trips it), the loop attaches at most one `recipe_proposal`
via one bounded `extract()` call — and only when the extraction looks like a
real recipe (at least one ingredient AND at least one step). The save question
rides at the **end of the answer document** (`ENREGISTRER CETTE RECETTE ?
OUI/NON`), so the proposal never displaces an answer the user is still reading,
and the confirmation read parks the idle deadline. `OUI` inserts the recipe with
the current user as owner and **bridges into the console**: the saved recipe
opens in detail mode at `ETAPE 1/N`. `NON` offers `OUVRIR sans enregistrer ?
OUI/NON`: `OUI` opens the extraction as an unsaved working copy
(`mode="detail"`, `dirty=True`) so the walk-through works and `:ENREGISTRER`
can save it later — unsaved extractions are no longer lost. A failed extraction
or an implausible one degrades to no proposal. Bare `recette` chat is
deliberately **not** treated as an explicit memory request
(`memory_session.explicit_request` no longer matches it), while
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

`:QR` in the `:COURSES` console shows a scannable QR code (existing local
`terminal_qr` G1 renderer, no new dependency) of the page's tailnet URL so a
phone can open the list. The URL comes from `MINITEL_COURSES_URL` when set
(machine-local `.env`, validated as a plain http(s) URL); otherwise it is
derived from the read-only `tailscale status` probe (MagicDNS name, else the
first tailnet IP) on the admin port 8080. Nothing is fetched, no listener or
binding changes, and an invalid or missing URL degrades to a fixed notice
instead of crashing the reader.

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
precedence, the chat proposal harness (gate, answer-document question, OUI
bridge, NON working copy), parked document reads, the `:ETAPE` round-trip, the
`:QR` tailnet link, shopping semantics, and the `/courses` route (CSRF, optional
PIN, no admin login). Run all checks in [TESTING.md](TESTING.md). Physical
Pi/Minitel validation remains separate: save a recipe from chat and get the
console bridge, walk the steps, `:ETAPE` round-trip from the ingredients screen,
park 6+ minutes on a recipe screen and resume, `:POUR 6`, ask for a substitution
and see the formatted proposal, `:ACHETER` → `:COURSES`, `:QR` scanned by a
phone over the tailnet, open `/courses` on a phone over the tailnet, confirm the
Maintenance counts, and confirm no recipe text enters automatic learning.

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

## Déploiement — 21 décembre 2026 (fix/recipes-console)

- Branche source : `fix/recipes-console`, cible déployée
  `deacee7d9c0cf77c58a1c4b1a3a3d6b3fef937f0` (correctifs console de la ronde de
  validation physique + `:QR` courses + recherche web par niveau avec routage
  retrieval pour la série 5).
- Révision précédemment déployée : `4b21bf720796d4181115bf43331486bc783da1bd`
  (intermédiaire `196f587…` déployé sur `develop` pendant la réconciliation du
  checkout, voir rollback ci-dessous).
- Déploiement en trois étapes documentées (`docs/RUNTIME.md`) : deux refus de
  preflight (`Checkout differs from deployed commit`, puis `Checkout differs from
  installed branch`) résolus par la réconciliation checkout↔runtime sur `develop`
  (`install_runtime.sh --branch develop` → `196f587…`), puis switch de branche
  vers `fix/recipes-console` @ `deacee7…` → `phase: "ready"`.
- Aucune migration : schéma toujours 4, tables `recipes`/`shopping_items` présentes ;
  sauvegarde pré-déploiement `users.pre-deploy-20261221-121737.sqlite3` (0600).
- Profils locaux vérifiés (non réécrits) : niveau 5 `mistral-5-0-nano` effort
  `low`, niveau 7 `mistral-5-0-flash` effort `high`.
- Vérifications : `runtime.json` branche `fix/recipes-console`, active `deacee7…`,
  previous `196f587…`, healthcheck 1 ; `minitel-chatgpt` et `admin-ui` actifs avec
  démarrages propres ; `GET /courses` → 200 ; `GET /healthz` → 200 ;
  `git fsck` propre.
- Suite hors-ligne sur `deacee7…` depuis le Pi : 1995 tests + 400 sous-tests
  passent ; seuls les 20 `test_real_power_dispatch_*` échouent (artefact hôte
  connu) ; Ruff et `export_requirements --check` verts.
- Rollback : `sudo /usr/local/sbin/minitel-runtime rollback` (cible `196f587…`,
  branche `develop`) ; ne rétrograde pas les données ni le schéma 4.
- Validation physique Minitel, téléphone tailnet et contrôles live Mistral
  (citations niveaux 3/9/11, `retrieval=True` niveaux 5/7, `search_disabled` sur `:I1`)
  : actions du propriétaire.
