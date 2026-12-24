#!/usr/bin/env bash
# Runbook: hard-purge every YOLO app, its data and its metadata except the smoke example.
#
# Context (2026-12-24 incident): the latest job 459781abc6b4 (app "lune") failed with
# "OSError: [Errno 28] No space left on device" during CODING. Root cause: the host /tmp
# tmpfs was 100% full and yolo/process.py buffers every podman invocation payload in
# tempfile.TemporaryFile(), which defaults to /tmp. The stale, minitel-owned /tmp content
# (wx, uv-venv, fix-venv, pytest-of-minitel, yolo-* leftovers, old logs) was already
# removed without elevation, restoring 1.4G. This runbook covers the remaining steps that
# need root: the retained data of previously deleted apps (sommeil, sleep were deleted
# with "retain") and the metadata.sqlite3 rows of every app except the smoke example.
# The live apps were already purged through the control API (delete+purge for depenses,
# then POST /api/v1/cleanup), which removed git/, releases/ and depenses' data/.
#
# Run as root on the mainframe:
#   sudo bash scripts/yolo_hard_purge_runbook.sh              # keep calc-smoke-02 (default)
#   sudo bash scripts/yolo_hard_purge_runbook.sh mon-app      # keep another smoke example
set -euo pipefail

CONFIG=/etc/yolo/config.json
TOKEN=/etc/yolo/control.token
STATE=/var/lib/yolo/state
KEEP=${1:-calc-smoke-02}

if [[ $EUID -ne 0 ]]; then
  echo "Run as root on the mainframe: sudo bash $0 [keep-app-id]" >&2
  exit 1
fi
[[ $KEEP =~ ^[a-z][a-z0-9-]{0,23}$ ]] || { echo "Invalid keep-app-id '$KEEP'" >&2; exit 1; }
[[ -d $STATE ]] || { echo "Missing $STATE" >&2; exit 1; }
command -v sqlite3 >/dev/null || { echo "sqlite3 is required" >&2; exit 1; }

echo "== Guard: /tmp must have headroom (yolo/process.py buffers builds in /tmp)"
df -h /tmp
if [[ $(df --output=pcent /tmp | tail -1 | tr -d ' %') -ge 90 ]]; then
  echo "FAIL: /tmp is >=90% full; clean stale files first (root-owned leftovers: find /tmp -maxdepth 1 -user root -mtime +3 ! -name 'systemd-private-*' -exec rm -rf {} +)" >&2
  exit 1
fi

echo "== Stop the supervisor for exclusive metadata access"
systemctl --user -M yolo@ stop yolo.service
sleep 1

DB=$STATE/metadata.sqlite3
cp -a "$DB" "$DB.purge-bak.$(date +%Y%m%d%H%M%S)"

echo "== Hard-purge metadata rows of every app except '$KEEP'"
sqlite3 "$DB" <<SQL
BEGIN;
DELETE FROM events WHERE job_id IN (SELECT id FROM jobs WHERE app_id <> '$KEEP');
DELETE FROM jobs WHERE app_id <> '$KEEP';
DELETE FROM releases WHERE app_id <> '$KEEP';
DELETE FROM applications WHERE id <> '$KEEP';
COMMIT;
VACUUM;
SQL
echo "remaining applications: $(sqlite3 "$DB" 'SELECT id FROM applications;')"
echo "remaining jobs: $(sqlite3 "$DB" 'SELECT COUNT(*) FROM jobs;') row(s), app_id=$(sqlite3 "$DB" 'SELECT DISTINCT app_id FROM jobs;' | tr '\n' ' ')"

echo "== Hard-purge leftover app files (data snapshots, git, releases) except '$KEEP'"
for root in "$STATE/data" "$STATE/git" "$STATE/releases"; do
  [[ -d $root ]] || continue
  for entry in "$root"/*; do
    [[ -e $entry ]] || continue
    name=$(basename "$entry")
    case $name in
      "$KEEP"|"$KEEP.git") continue ;;
    esac
    rm -rf -- "$entry"
    echo "removed $entry"
  done
done
rm -rf "$STATE"/work/job-* 2>/dev/null || true

echo "== State after purge"
du -sh "$STATE" 2>/dev/null || true
df -h "$STATE/data" 2>/dev/null || true

echo "== Restart the supervisor and verify"
systemctl --user -M yolo@ start yolo.service
listening=0
for _ in $(seq 1 15); do
  if ss -ltn | grep -q ':8766 '; then listening=1; break; fi
  sleep 1
done
[[ $listening -eq 1 ]] || { echo "FAIL: nothing listening on 8766; journalctl _UID=1001 -u yolo.service --no-pager -n 30" >&2; exit 1; }

apps=$(curl -fsS -H "Authorization: Bearer $(cat "$TOKEN")" http://127.0.0.1:8766/api/v1/apps)
echo "$apps"
echo "$apps" | grep -q "\"id\": \"$KEEP\"" || { echo "FAIL: $KEEP missing from /api/v1/apps" >&2; exit 1; }
count=$(echo "$apps" | python3 -c "import json,sys; print(len(json.load(sys.stdin)['applications']))")
[[ $count -eq 1 ]] || { echo "FAIL: expected exactly 1 application, got $count" >&2; exit 1; }
echo "OK: only '$KEEP' remains; control API healthy on 127.0.0.1:8766"
