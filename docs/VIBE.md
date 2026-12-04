# VIBE on the Minitel

Install the [independent mainframe service](https://github.com/perjules/mainframe-maintenance/blob/feature/vibe/docs/VIBE.md)
and enrol its dedicated password over SSH. Deploy the Minitel feature/vibe
branch through the existing admin branch workflow when a restart is convenient.
No new Minitel runtime dependency, network port or ordinary chat tool is needed.
To roll back, switch to feature/yolo. Stop the independent service separately
once its work is complete.

## First use

1. In admin → Intelligence → VIBE, optionally map the six dial positions to
   installed Vibe CLI aliases. Blank uses Vibe's configured default. The ordinary
   chat profiles, prompts and temperature settings remain independent.
2. From normal chat type `:VIBE` and ENVOI. The two-step colon command works too.
   Wait for the private password prompt. Type the dedicated password and ENVOI.
   The keyboard stays invisible during password entry. Never append a password
   to a command or include it in a prompt.
3. The console opens the last selected conversation. Type a task and ENVOI.
   A new conversation samples the dial at first submission. Vibe 3.2.1 pins
   the model on resume. Turning the wheel affects the next new conversation.
   The I indicator is the dial position. Use :ETAT for the initial selection,
   latest reported model when available, next alias and native session ID.
4. Activity updates as entries arrive. The arrow marks the newest slot.
   Public reasoning summaries depend on the provider. A quiet interval can
   mean a long tool call. Type a draft while waiting. ENVOI during a busy
   run keeps it for manual submission. No prompt is queued automatically.
5. The final reply replaces the activity screen. SUITE and RETOUR page locally.
   ANNULATION clears typing. GUIDE displays help. SOMMAIRE locks and leaves
   work running. Unlock again to reattach. Fifteen minutes without keyboard
   activity also locks the screen, even during execution.

| Command | Action |
|---|---|
| :NOUVEAU | Select an empty conversation. No model call until the first prompt. |
| :SESSIONS | List recent console conversations with temporary numbers. |
| :REPRENDRE n | Select an entry from that list. |
| :ETAT | Show model information and full native ID for SSH resume. |
| :ACTIVITE | Read recent public summaries. |
| :REPONSE | Return to the live view or last answer. |
| :STOP | Request interruption. Work already done can persist. |
| :CASIER | Insert the existing exchange path and sharing reminder into an editable prompt. |
| :AIDE | Show local commands. |
| :QUITTER | Lock and detach. |
| :LOGOUT | Lock and log out of MinitelGPT. |

The casier remains the existing temporary phone exchange. Complete the inserted
prompt with a filename or task. For example, ask Vibe to read instructions.md,
write rapport.md there, grant the exchange group read access and give you three
lines on the CRT. Files expire. Keep private material out of the exchange.

## Privacy and recovery

One shared operator password grants access to the same recent conversations
from any eligible normal chat. The backend checks it independently of web admin.
No VIBE prompt or result is submitted to ordinary chat, recall, printing or
memory consolidation. Vibe still keeps its own history, and the supervisor
caches recent results privately. This is a powerful local operator account.
See the service guide for the same-account trust boundary.

If the connection drops, reopen :VIBE and inspect :ETAT before repeating work.
The latest result is cached per conversation. An unknown outcome can include
completed changes. For manual takeover wait for the current writer to finish,
then use the full ID with vibe --resume from ~/vibe-minitel. SSH changes are
visible in native context on the next turn. Cached results describe console runs.

## Physical acceptance

- Check missing service, bad password, hidden echo, correction and clean exit.
- Turn the dial before first ENVOI and during work. Compare :ETAT with the
  expected alias. Verify a follow-up and a fresh conversation at another level.
- Exercise a harmless file read, a long answer, paging, a draft during work,
  :STOP, casier transfer and resume via SSH.
- Leave during execution. Confirm reauthentication and recovery after a frontend
  restart. Check idle lock and disconnect on the actual Matra.
- Check ordinary chat, recall, memory, the dial, Journal and YOLO afterwards.
