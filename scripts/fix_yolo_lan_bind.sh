#!/usr/bin/env bash
# Runbook: repair the YOLO supervisor when the mainframe's LAN IP changes.
#
# The supervisor (yolo.service, user "yolo") crash-loops with
# "OSError: [Errno 99] Cannot assign requested address" when the lan_bind address
# in /etc/yolo/config.json is not assigned to this host, because it dies while
# binding the public listener before serving the control API on 127.0.0.1:8766.
# The Minitel's :YOLO panel then shows "Superviseur YOLO indisponible".
#
# Run as root on the mainframe:
#   sudo bash scripts/fix_yolo_lan_bind.sh auto       # detect current LAN IP, full LAN access (default)
#   sudo bash scripts/fix_yolo_lan_bind.sh loopback   # control API on 127.0.0.1:8766 only, DHCP-proof
#   sudo bash scripts/fix_yolo_lan_bind.sh home       # back on the home Wi-Fi with the reserved IP
#   sudo bash scripts/fix_yolo_lan_bind.sh lan 192.168.1.89   # explicit current IP, full LAN access
set -euo pipefail

CONFIG=/etc/yolo/config.json
TOKEN=/etc/yolo/control.token
HOME_IP=192.168.1.170
HOME_SUBNET=192.168.1.0/24
MODE=${1:-auto}
ARG=${2:-}

if [[ $EUID -ne 0 ]]; then
  echo "Run as root on the mainframe: sudo bash $0 [auto|loopback|home|lan <ip>]" >&2
  exit 1
fi
[[ -f $CONFIG ]] || { echo "Missing $CONFIG" >&2; exit 1; }
[[ -f $TOKEN ]] || { echo "Missing $TOKEN" >&2; exit 1; }

case $MODE in
  loopback|home|auto) ;;
  lan) [[ $ARG =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Usage: $0 lan <ipv4>" >&2; exit 1; } ;;
  *) echo "Unknown mode '$MODE' (use auto|loopback|home|lan <ip>)" >&2; exit 1 ;;
esac

if [[ $MODE == auto ]]; then
  # Primary LAN address: the source address of the default route, else first private IPv4.
  ARG=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)
  if [[ ! $ARG =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    ARG=$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^(192\.168\.|10\.|172\.(1[6-9]|2[0-9]|3[01])\.)' | head -1)
  fi
  [[ $ARG =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Could not detect the current LAN IP; use: $0 lan <ip>" >&2; exit 1; }
  MODE=lan
  echo "Detected current LAN IP: $ARG"
fi

cp -a "$CONFIG" "$CONFIG.bak.$(date +%Y%m%d%H%M%S)"

python3 - "$CONFIG" "$MODE" "$ARG" "$HOME_IP" "$HOME_SUBNET" <<'PY'
import ipaddress
import json
import sys

path, mode, arg, home_ip, home_subnet = sys.argv[1:6]
with open(path, encoding="utf-8") as source:
    config = json.load(source)

if mode == "loopback":
    # Control API on 127.0.0.1:8766 only; no public LAN listener. Survives DHCP
    # address changes. QR/LAN access to generated apps stays off until home/lan.
    config["lan_bind"] = ""
    config["lan_subnet"] = ""
elif mode == "home":
    config["lan_bind"] = home_ip
    config["lan_subnet"] = home_subnet
    config["public_base"] = f"http://{home_ip}:8767"
else:  # lan <ip>
    addr = ipaddress.IPv4Address(arg)
    config["lan_bind"] = str(addr)
    config["lan_subnet"] = str(ipaddress.IPv4Network(f"{addr}/24", strict=False))
    config["public_base"] = f"http://{addr}:8767"

with open(path, "w", encoding="utf-8") as target:
    json.dump(config, target, indent=2, ensure_ascii=False)
    target.write("\n")
print(f"config updated: mode={mode} lan_bind={config['lan_bind']!r} public_base={config['public_base']!r}")
PY

systemctl --user -M yolo@ restart yolo.service

# The restart races the previous crash-loop iteration; poll instead of a fixed sleep.
listening=0
for _ in $(seq 1 15); do
  if ss -ltn | grep -q ':8766 '; then listening=1; break; fi
  sleep 1
done
if [[ $listening -ne 1 ]]; then
  echo "FAIL: nothing listening on 8766; inspect: journalctl _UID=1001 -u yolo.service --no-pager -n 30" >&2
  exit 1
fi
echo "OK: supervisor listening on 127.0.0.1:8766"

if curl -fsS -H "Authorization: Bearer $(cat "$TOKEN")" http://127.0.0.1:8766/api/v1/apps; then
  echo
  echo "OK: :YOLO panel works on the Minitel (:YOLO puis LISTE); QR links use $(grep -o '"public_base": "[^"]*"' "$CONFIG")."
else
  echo "FAIL: control API answered with an error; check the token and journal." >&2
  exit 1
fi
