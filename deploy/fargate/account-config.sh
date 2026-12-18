#!/bin/sh
# The account page's settings (site/account/config.json), written at start from the task's own
# (INSTANCES-DESIGN.md):  each instance has its own people's pool and host names, so none is in the
# image.  Without ACCOUNT_POOL the file in the image stays (the pilot's, before 18 December 2026).
# Run by nginx's image at start (/docker-entrypoint.d/32-aiab-account-config.sh).
set -eu
[ -n "${ACCOUNT_POOL:-}" ] || { echo "account-config: the image's own"; exit 0; }
clean() { printf '%s' "$1" | tr -cd "$2"; }
pool=$(clean "$ACCOUNT_POOL" 'A-Za-z0-9_-')
client=$(clean "${ACCOUNT_CLIENT:-}" 'A-Za-z0-9')
host=$(clean "${SIGNIN_HOST:-}" 'A-Za-z0-9.-')
service=$(clean "${PUBLIC_HOST:-}" 'A-Za-z0-9.-')
account=$(clean "${ACCOUNT_HOST:-}" 'A-Za-z0-9.-')
factor=$(clean "${SECOND_FACTOR:-required}" 'a-z')
out="${SITE_ROOT:-/usr/share/nginx/aiab}/account/config.json"
printf '{\n  "pool": "%s",\n  "client": "%s",\n  "host": "%s",\n  "service": "%s",\n  "account": "%s",\n  "secondFactor": "%s"\n}\n' \
    "$pool" "$client" "$host" "$service" "$account" "$factor" > "$out.new"
mv "$out.new" "$out"
echo "account-config: pool $pool"
