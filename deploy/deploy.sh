#!/usr/bin/env bash
set -euo pipefail

# Idempotent deploy script for seattle1.ecnet.top (behind trojan-go + Nginx)
# Usage on VPS:
#   sudo bash /opt/jc-apts/deploy/deploy.sh
# Options:
#   --keep-data   Keep existing /var/www/jc-apts/data.json (useful if cron refreshes it)
#   --refresh     Run scripts/refresh_data.py against /var/www/jc-apts/data.json after deploy

REPO_URL="https://github.com/ecsark/jc-apts.git"
REPO_DIR="${REPO_DIR:-/opt/jc-apts}"
WEB_ROOT="${WEB_ROOT:-/var/www/jc-apts}"
HOST_NAME="${HOST_NAME:-seattle1.ecnet.top}"

KEEP_DATA=0
RUN_REFRESH=0

for arg in "$@"; do
  case "$arg" in
    --keep-data) KEEP_DATA=1 ;;
    --refresh)   RUN_REFRESH=1 ;;
    -h|--help)
      sed -n '3,9p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

echo "==> Updating repository in $REPO_DIR"
if [ -d "$REPO_DIR/.git" ]; then
  git -c safe.directory="$REPO_DIR" -C "$REPO_DIR" fetch --prune origin
  git -c safe.directory="$REPO_DIR" -C "$REPO_DIR" pull --ff-only origin main
else
  mkdir -p "$(dirname "$REPO_DIR")"
  git clone "$REPO_URL" "$REPO_DIR"
fi

echo "==> Publishing static dashboard to $WEB_ROOT"
mkdir -p "$WEB_ROOT"
chmod 755 "$WEB_ROOT"

install -m 644 -o root -g root \
  "$REPO_DIR/jersey_city_apartment_daycare_tracking_dashboard.html" \
  "$WEB_ROOT/index.html"

if [ -d "$REPO_DIR/floorplans" ]; then
  echo "==> Publishing downloaded floor plans from $REPO_DIR/floorplans"
  mkdir -p "$WEB_ROOT/floorplans"
  chmod 755 "$WEB_ROOT/floorplans"
  cp -a "$REPO_DIR/floorplans/." "$WEB_ROOT/floorplans/"
  find "$WEB_ROOT/floorplans" -type f -exec chmod 644 {} +
fi

if [ "$KEEP_DATA" -eq 1 ] && [ -f "$WEB_ROOT/data.json" ]; then
  echo "==> Keeping existing $WEB_ROOT/data.json (--keep-data)"
else
  install -m 644 -o root -g root \
    "$REPO_DIR/data.json" \
    "$WEB_ROOT/data.json"
fi

if [ "$RUN_REFRESH" -eq 1 ]; then
  echo "==> Running refresh_data.py against $WEB_ROOT/data.json"
  CONFIG_ARGS=()
  if [ -f "$REPO_DIR/scripts/sources.json" ]; then
    CONFIG_ARGS=(--config "$REPO_DIR/scripts/sources.json")
  fi
  /usr/bin/python3 "$REPO_DIR/scripts/refresh_data.py" \
    --data-path "$WEB_ROOT/data.json" \
    "${CONFIG_ARGS[@]}"
fi

echo "==> Checking Nginx and local endpoint"
nginx -t
systemctl reload nginx

HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" -H "Host: $HOST_NAME" "http://127.0.0.1/jc-apts/")
echo "==> Local Nginx check (http://127.0.0.1/jc-apts/ with Host: $HOST_NAME): HTTP $HTTP_CODE"
ls -la "$WEB_ROOT"
