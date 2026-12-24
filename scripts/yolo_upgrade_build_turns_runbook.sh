#!/usr/bin/env bash
# Runbook: upgrade the YOLO supervisor to the build_turns release and remove the
# practical build limits, then print the command that relaunches the lune task.
#
# Context (2026-12-24): lune jobs fail with "Vibe reached its turn limit" because the
# deployed release d1044d8 hardcodes vibe --max-turns 24 (yolo/backends.py). Commit
# 157b73d in ~/mainframe-maintenance adds a configurable build_turns (1..500), widens
# build_seconds to 4 h, and surfaces the failure reason inline in the jobs list.
# The build image needs no rebuild: --max-turns is passed as an argument.
#
# "Without limits" here means the maximum the release allows: build_turns=500,
# build_seconds=14400 (4 h), build_tokens=4000000. Memory/storage/podman caps still
# apply per container, and the host headroom check still gates admission.
#
# Run as root on the mainframe:
#   sudo bash scripts/yolo_upgrade_build_turns_runbook.sh [commit]   # default 157b73d...
set -euo pipefail

REPO=/home/minitel/mainframe-maintenance
UV=/home/minitel/.local/bin/uv
CONFIG=/etc/yolo/config.json
TOKEN=/etc/yolo/control.token
STATE=/var/lib/yolo/state
COMMIT=${1:-157b73d478a19af817bb7027717fdc6ea633f7ac}

if [[ $EUID -ne 0 ]]; then
  echo "Run as root on the mainframe: sudo bash $0 [commit]" >&2
  exit 1
fi
[[ $COMMIT =~ ^[a-f0-9]{40}$ ]] || { echo "Invalid commit '$COMMIT'" >&2; exit 1; }
[[ -d $REPO && -x $UV && -f $CONFIG && -f $TOKEN ]] || { echo "Missing $REPO, $UV, $CONFIG or $TOKEN" >&2; exit 1; }

echo "== Verify a clean checkout of the target commit"
git -c "safe.directory=$REPO" -C "$REPO" rev-parse HEAD | grep -qx "$COMMIT" \
  || { echo "$REPO HEAD is not $COMMIT; checkout the release commit first" >&2; exit 1; }
[[ -z $(git -c "safe.directory=$REPO" -C "$REPO" status --porcelain --untracked-files=no) ]] \
  || { echo "$REPO has local modifications; install.sh requires a clean tree" >&2; exit 1; }

PREVIOUS=$(readlink /opt/yolo/current)
echo "== Current release: $PREVIOUS (rollback target)"

echo "== Stop the supervisor (no live build must be active)"
systemctl --user -M yolo@ stop yolo.service

echo "== Back up stopped metadata and config"
ts=$(date +%Y%m%d%H%M%S)
cp -a "$STATE/metadata.sqlite3" "$STATE/metadata.sqlite3.upg-bak.$ts"
for extra in "$STATE/metadata.sqlite3-wal" "$STATE/metadata.sqlite3-shm"; do
  [[ -e $extra ]] && cp -a "$extra" "$extra.upg-bak.$ts"
done
cp -a "$CONFIG" "$CONFIG.upg-bak.$ts"

echo "== Install the new immutable release and flip the symlink"
bash "$REPO/yolo/deploy/install.sh" "$COMMIT" "$UV"
readlink /opt/yolo/current

echo "== Max out the build limits in $CONFIG"
python3 - "$CONFIG" <<'PY'
import json
import sys

path = sys.argv[1]
with open(path, encoding="utf-8") as source:
    config = json.load(source)
config["build_turns"] = 500      # vibe --max-turns ceiling of the release
config["build_seconds"] = 14400  # 4 h wall-clock budget per build attempt
config["build_tokens"] = 4000000  # token ceiling of the release
with open(path, "w", encoding="utf-8") as target:
    json.dump(config, target, indent=2, ensure_ascii=False)
    target.write("\n")
print(f"config updated: build_turns={config['build_turns']} build_seconds={config['build_seconds']} "
      f"build_tokens={config['build_tokens']}")
PY

echo "== Restart the supervisor and verify"
systemctl --user -M yolo@ daemon-reload
systemctl --user -M yolo@ start yolo.service
listening=0
for _ in $(seq 1 15); do
  if ss -ltn | grep -q ':8766 '; then listening=1; break; fi
  sleep 1
done
[[ $listening -eq 1 ]] || { echo "FAIL: nothing listening on 8766; journalctl _UID=1001 -u yolo.service --no-pager -n 30" >&2; exit 1; }
status=$(curl -fsS -H "Authorization: Bearer $(cat "$TOKEN")" http://127.0.0.1:8766/api/v1/status)
echo "$status"
echo "$status" | python3 -c "
import json, sys
d = json.load(sys.stdin)
assert d.get('build_turns') == 500 and d.get('build_seconds') == 14400 and d.get('build_tokens') == 4000000, d
" || { echo "FAIL: build limits not active; config rejected?" >&2; exit 1; }
echo "OK: release $COMMIT live, build limits maxed (turns=500, seconds=14400, tokens=4000000)"
echo
echo "== Relaunch the exact lune task (original requirement, from failed job 459781abc6b4):"
echo "curl -fsS -H \"Authorization: Bearer \$(cat $TOKEN)\" -H 'Content-Type: application/json' \\"
echo "  -X POST http://127.0.0.1:8766/api/v1/jobs -d '{\"app_id\":\"lune\",\"operation\":\"create\",\"payload\":\"un traqueur de phases de lune avec visualisation graphique en forme de plot phase vs. date\"}'"
