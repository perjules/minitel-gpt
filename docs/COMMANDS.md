# Explicit terminal commands

The first character `:` selects a fixed command. `:MAIL` opens mail directly;
`MAIL` without the prefix is conversation input and may be interpreted by the
normal conversational tools. Command selection itself is local. A selected
command may still contact Gmail, PRONOTE, the home controller or Mistral to perform
its advertised work.

Submitting `:` alone clears the input and arms command mode for exactly the next
submission. For example, submit `:`, then `MAIL`. Empty commands and unknown
commands produce a local message; they must never fall through to general chat.
The pending state belongs to the current console and is discarded on exit/reset.

Use `:AIDE` for the main command overview. Common entries are `:MAIL`, `:PRONOTE`,
`:JOURNAL INTIME`, `:AIRZONE`, `:3615`, `:CALC`, `:NOEL`, `:RECETTES`, `:RECETTE n`,
`:COURSES`, `:MAJ`, `:IMPRIMER`, `:SOMMAIRE`, `:SESSIONS`, `:REPRENDRE`, `:LOGOUT`
and `:INTELLIGENCE 11` (or `:I 11`; `:I` shows the current level). Availability depends on installed/configured services.

`:RECETTES` lists the household recipe register; `:RECETTE n` opens one for a
step-by-step walk-through (`SUITE`/`RETOUR` navigate steps, `:INGREDIENTS` /
`:MATERIEL` show paged lists, `:ETAPE` returns to the instructions at the same
step, `:POUR k` scales quantities, typed text asks the chef, `:ENREGISTRER`
saves a working copy, `:ACHETER` sends ingredients to the list). `:COURSES`
opens the shared household shopping list (`AJOUTE <texte>`, a number toggles
bought, `<n> SUPPRIME` removes, `VIDER` clears after `OUI`, `:QR` shows a QR
code of the tailnet web mirror). The same list is mirrored on the phone-friendly
`/courses` web page over the tailnet. See [RECIPES.md](RECIPES.md). Recipe
commands and recipe intent are dispatched before the memory console.

`:SESSIONS` lists the current profile's recent closed conversations with a number,
date and first question. `:REPRENDRE n` resumes one; bare `:REPRENDRE` resumes the
most recent. The archived transcript is displayed page by page and its ordinary
chat turns are restored as conversation context. The old session is never
modified and the conversation continues under a new session ID. Only the
profile's own sessions are listed, and recalled text never enters automatic
learning.

Inside a console, prefix its commands too: `:LIRE 2`, `:ENVOYER`, `:NOTES`,
`:ENREGISTRER`, `:QUITTER`. Shortcuts put the colon first: `:T texte`, `:M corrections`,
`:E`, `:Q`. Their meaning remains scoped to the active service; e.g. `:E` sends a
reviewed mail draft but saves a reviewed journal entry. Old `T:` syntax is no longer
a keyboard command. Internal service adapters retain their existing interfaces.

Passwords and the answers to explicit confirmation/selection prompts are literal:
enter the password, `OUI`/`NON`, an offered number or a requested value without a
prefix. Passwords beginning with `:` remain passwords. Physical function keys keep
their existing roles. Rose's safety word remains immediately effective.

For loaded pages use SUITE/RETOUR, or `:SUITE`/`:PRECEDENT`. Source links use
`:LIEN n`. Ordinary text must not be mistaken for page navigation.

## Offline verification and physical acceptance

Regression coverage must verify command selection, unknown-command isolation,
mail draft review/send guards, journal ciphertext/password behavior, PRONOTE
navigation, Rose stop handling, controller confirmation and cancellation/reset.
Use synthetic accounts and mocked services only. Physical acceptance remains:

1. Submit `:` and verify the input clears and the command indicator appears.
2. Submit `AIDE`; check that the next ordinary submission returns to conversation.
3. Test direct commands, one-shot commands, unknown commands and shortcuts in each
   enabled console, including from intermediate pages.
4. Check passwords beginning with `:`, confirmation answers, SUITE/RETOUR/GUIDE,
   SOMMAIRE, logout, idle expiry and reconnect.
5. Verify a mail can be sent only after the current draft has been fully reviewed.

Offline validation for this implementation: 1,743 tests and 400 subtests passed;
one sudoers syntax check was skipped because `visudo` is unavailable. After the
final dispatcher validation review, all 56 affected command/mail/document/Christmas
tests passed again. Ruff, locked dependency sync, requirements export consistency
and whitespace checks passed. These checks do not replace the physical acceptance
steps above.

## Power controls

Use `:REBOOT` to restart the Pi, or `:SHUTDOWN` / `:POWEROFF` to shut it down.
French aliases are `:REDEMARRER` / `:REDÉMARRER` and `:ARRET` / `:ARRÊT`.
The original `:MAINFRAME --reboot` and `:MAINFRAME --shutdown` remain supported.
Submit `:` first to use any of these names as the next one-shot command.
Each requires typing literal `OUI` then ENVOI at the confirmation prompt;
other input cancels. Unprefixed words stay ordinary conversation. Matching is
case-insensitive and exact; arguments or extra text are rejected as commands.
