#!/usr/bin/env bash
# Pi only. Switch existing services to the demo tree, preserving original units.
set -euo pipefail
[[ $# == 1 && ( $1 == demo || $1 == original ) ]] || { echo "Usage: sudo bash $0 demo|original" >&2; exit 2; }
[[ $(id -u) == 0 ]] || { echo 'Run with sudo.' >&2; exit 2; }
mode=$1
APP=/home/airone/dev/solar-eclipse-trigger-sony-3c4
VENV=/home/airone/solartrigger/venv
ORIGINAL=/home/airone/solar-eclipse-trigger-prod
NGINX_LINK=/etc/nginx/sites-enabled/solareclipse
NGINX_CONFIG=$(readlink -f "$NGINX_LINK")
[[ -f $NGINX_CONFIG ]] || { echo 'Nginx site missing.' >&2; exit 1; }
if [[ $mode == demo ]]; then STATIC="$APP/flask_app/static"; else STATIC="$ORIGINAL/static"; fi
[[ -f "$STATIC/js/solartrigger.js" && -f "$STATIC/css/solartrigger.css" ]] || { echo 'Static assets missing.' >&2; exit 1; }

RUNTIME=solartrigger-runtime.service
PORTAL=solareclipse.service
OLD_RUNTIME=solartrigger-runtime-3c4.service
OLD_PORTAL=solartrigger-portal-3c4.service
R_DIR=/etc/systemd/system/$RUNTIME.d
P_DIR=/etc/systemd/system/$PORTAL.d
R_FILE=$R_DIR/zz-solartrigger-demo.conf
P_FILE=$P_DIR/zz-solartrigger-demo.conf
[[ -x $VENV/bin/python && -x $VENV/bin/gunicorn && -f $APP/backend/runtime_daemon.py && -f $APP/flask_app/wsgi.py ]] || { echo 'Demo tree or venv missing.' >&2; exit 1; }
if [[ $mode == demo ]]; then
  [[ -x $APP/native/sony_sdk/build-native/sony-sdk-bridge ]] || { echo 'Build the native Sony bridge first.' >&2; exit 1; }
  systemctl is-active --quiet nginx.service || { echo 'Nginx not active; refusing to expose credentials over HTTP.' >&2; exit 1; }
  # Source archive stores audio in Sounds/, not in flask_app/static/.
  [[ -f "$APP/Sounds/human_wav/1.wav" ]] || { echo 'Demo audio missing.' >&2; exit 1; }
  if [[ ! -e "$STATIC/sounds" && ! -L "$STATIC/sounds" ]]; then
    ln -s ../../Sounds "$STATIC/sounds"
  fi
  [[ $(readlink -f "$STATIC/sounds") == "$APP/Sounds" && -f "$STATIC/sounds/contact.wav" ]] || { echo 'Unexpected demo sounds path; refusing to overwrite.' >&2; exit 1; }
fi
systemctl is-active --quiet nginx.service
nginx -t
# Stage the exact /static/ location change without touching the live site.
backup_dir=$(mktemp -d /tmp/solartrigger-switch.XXXXXX)
trap 'rm -rf -- "$backup_dir"' EXIT
cp -a "$NGINX_CONFIG" "$backup_dir/nginx.old"
PYTHONPATH="$APP" "$VENV/bin/python" - "$NGINX_CONFIG" "$backup_dir/nginx.new" "$ORIGINAL/static/" "$APP/flask_app/static/" "$STATIC/" <<'PYTHON'
from pathlib import Path
import sys
from backend.frontend_assets import rewrite_static_alias
source, destination, original, demo, target = sys.argv[1:]
Path(destination).write_text(rewrite_static_alias(Path(source).read_text(), original, demo, target))
PYTHON

check_idle() {
  local service=$1 socket=$2
  if systemctl is-active --quiet "$service"; then
    (cd "$APP"; PYTHONPATH="$APP" "$VENV/bin/python" - "$socket" <<'PY'
import sys
from backend.runtime_rpc import RuntimeClient
busy = RuntimeClient(sys.argv[1]).call('trigger.any_active_or_starting')
print(f'{sys.argv[1]}: trigger busy={busy}')
if busy is not False:
    raise SystemExit('Refusing to switch with an active or starting trigger.')
PY
    )
  fi
}
# Preflight before touching a portal, then close browser admission and check again.
check_idle "$RUNTIME" /run/solartrigger/runtime.sock
check_idle "$OLD_RUNTIME" /run/solartrigger-3c4/runtime.sock
normal_portal=0; old_portal=0
if systemctl is-active --quiet "$PORTAL"; then normal_portal=1; systemctl stop "$PORTAL"; fi
if systemctl is-active --quiet "$OLD_PORTAL"; then old_portal=1; systemctl stop "$OLD_PORTAL"; fi
if ! check_idle "$RUNTIME" /run/solartrigger/runtime.sock || ! check_idle "$OLD_RUNTIME" /run/solartrigger-3c4/runtime.sock; then
  if ((normal_portal)); then systemctl start "$PORTAL"; fi
  if ((old_portal)); then systemctl start "$OLD_PORTAL"; fi
  exit 1
fi
if systemctl is-active --quiet "$OLD_RUNTIME"; then systemctl stop "$OLD_RUNTIME"; fi
normal_runtime=0
if systemctl is-active --quiet "$RUNTIME"; then normal_runtime=1; systemctl stop "$RUNTIME"; fi
# Back up the owned overrides as well as the Nginx file. On a failed
# switch restore the prior config and restart the previously active units.
for key in R P; do
  if [[ $key == R ]]; then file=$R_FILE; else file=$P_FILE; fi
  if [[ -e $file ]]; then cp -a "$file" "$backup_dir/$key.conf"; fi
done
rollback_switch() {
  local rc=$?
  trap - EXIT
  if ((rc)); then
    echo 'Switch failed; restoring prior service and Nginx configuration.' >&2
    set +e
    systemctl stop "$PORTAL" "$RUNTIME"
    cat "$backup_dir/nginx.old" > "$NGINX_CONFIG"
    for key in R P; do
      if [[ $key == R ]]; then file=$R_FILE; else file=$P_FILE; fi
      if [[ -f $backup_dir/$key.conf ]]; then
        install -d "$(dirname "$file")"
        cp -a "$backup_dir/$key.conf" "$file"
      else
        rm -f -- "$file"
      fi
    done
    systemctl daemon-reload
    nginx -t && systemctl reload nginx.service
    if ((normal_runtime)); then systemctl start "$RUNTIME"; fi
    if ((normal_portal)); then systemctl start "$PORTAL"; fi
    # Transient units are removed when stopped, so do not claim they can be
    # restored; the normal persistent services are the supported test path.
  fi
  rm -rf -- "$backup_dir"
  exit "$rc"
}
trap rollback_switch EXIT
cat "$backup_dir/nginx.new" > "$NGINX_CONFIG"
nginx -t
# Only these two owned drop-ins are created/removed. Original units and data untouched.
if [[ $mode == demo ]]; then
  install -d -m 0755 "$R_DIR" "$P_DIR"
  cat > "$R_FILE" <<UNIT
[Service]
WorkingDirectory=$APP
UMask=0002
Environment="PYTHONPATH=$APP"
Environment="SOLARTRIGGER_ROOT=$APP"
Environment="SOLARTRIGGER_RUNTIME_SOCKET=/run/solartrigger/runtime.sock"
Environment="SOLARTRIGGER_RUNTIME_SOCKET_GROUP=airone"
Environment="SOLARTRIGGER_CAMERA_IPC_DIR=/run/solartrigger/camera-ipc"
Environment="SOLARTRIGGER_ADMISSION_LOCK=/run/solartrigger/admission.lock"
ExecStart=
ExecStart=$VENV/bin/python -m backend.runtime_daemon --root $APP --socket /run/solartrigger/runtime.sock
UNIT
  cat > "$P_FILE" <<UNIT
[Service]
WorkingDirectory=$APP
UMask=0002
Environment="PYTHONPATH=$APP:$APP/flask_app"
Environment="SOLARTRIGGER_ROOT=$APP"
Environment="SOLARTRIGGER_RUNTIME_CLIENT=1"
Environment="SOLARTRIGGER_RUNTIME_SOCKET=/run/solartrigger/runtime.sock"
Environment="SOLARTRIGGER_ADMISSION_LOCK=/run/solartrigger/admission.lock"
ExecStart=
ExecStart=$VENV/bin/gunicorn --worker-class gthread --workers 1 --threads 4 --bind 127.0.0.1:5000 --timeout 120 wsgi:app
UNIT
else
  rm -f -- "$R_FILE" "$P_FILE"
fi
systemctl daemon-reload
systemctl start "$RUNTIME"
systemctl start "$PORTAL"
systemctl reload nginx.service
# Check service paths instead of assuming that the drop-ins took precedence.
if [[ $mode == demo ]]; then
  [[ $(systemctl show "$RUNTIME" -p WorkingDirectory --value) == "$APP" ]]
  [[ $(systemctl show "$PORTAL" -p WorkingDirectory --value) == "$APP" ]]
  curl --fail --silent --show-error --retry 8 --retry-connrefused --retry-delay 1 --max-time 10 http://127.0.0.1:5000/api/sony-wifi/list
  echo
fi
# Check the actual HTTPS site, not only Gunicorn. Local test cert may be self-signed.
for asset in js/solartrigger.js css/solartrigger.css sounds/contact.wav; do
  curl -kfsS --max-time 10 --resolve trigger1.local:443:127.0.0.1 \
    "https://trigger1.local/static/$asset?v=$(date +%s)" -o "$backup_dir/asset"
  cmp -s "$backup_dir/asset" "$STATIC/$asset"
done
if [[ $mode == demo ]]; then
  curl -kfsS --max-time 10 --resolve trigger1.local:443:127.0.0.1 \
    https://trigger1.local/ -o "$backup_dir/index.html"
  digest=$(sha256sum "$STATIC/js/solartrigger.js" | cut -d' ' -f1)
  grep -Fq "/static/js/solartrigger.js?v=$digest" "$backup_dir/index.html"
  curl -kfsS --max-time 10 --resolve trigger1.local:443:127.0.0.1 \
    https://trigger1.local/static/sounds/human_wav/1.wav -o "$backup_dir/asset"
  cmp -s "$backup_dir/asset" "$STATIC/sounds/human_wav/1.wav"
fi
systemctl is-active "$RUNTIME" "$PORTAL" solartrigger-indi.service
systemctl show "$RUNTIME" "$PORTAL" -p WorkingDirectory
printf 'Mode: %s. Use the usual SolarTrigger HTTPS site.\n' "$mode"
