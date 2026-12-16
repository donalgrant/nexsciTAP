#!/bin/sh
# Run by nginx's image at start (/docker-entrypoint.d/), before nginx itself.
#
# The TAP server beside this proxy refuses any request that does not carry a
# secret made fresh for each task (security review of 12 December 2026, item 4):
# Firefly, in the same task, could otherwise ask the server's port directly.
# The TAP container writes it to PROXY_SECRET_FILE, in a volume this container
# shares and Firefly's does not;  here it becomes $tap_secret, which every route
# to the TAP server sends as X-Proxy-Secret (nginx.conf.template).  With no file
# the value is empty, nginx sends no such header, and the server asks for none.
#
# A second key, in VIEWER_KEY_FILE in the same volume, signs the proxy's word to
# Firefly of who its viewer is (njs/statement.js), and becomes $statement_key.
# It is never sent to anyone.  With no file nothing is signed.
set -eu
secret=""
if [ -n "${PROXY_SECRET_FILE:-}" ]; then
    if [ ! -s "$PROXY_SECRET_FILE" ]; then
        echo "proxy-secret: $PROXY_SECRET_FILE is missing or empty" >&2
        exit 1
    fi
    secret=$(tr -cd 'A-Za-z0-9_-' < "$PROXY_SECRET_FILE")
fi
umask 077
printf 'map $host $tap_secret { default "%s"; }\n' "$secret" > "${NGINX_CONF_D:-/etc/nginx/conf.d}/00-tap-secret.conf"
if [ -n "$secret" ]; then echo "proxy-secret: the TAP server's secret is in use"; else echo "proxy-secret: none asked"; fi

key=""
if [ -n "${VIEWER_KEY_FILE:-}" ]; then
    if [ ! -r "$VIEWER_KEY_FILE" ]; then
        echo "proxy-secret: $VIEWER_KEY_FILE cannot be read" >&2
        exit 1
    fi
    key=$(tr -cd 'A-Za-z0-9_-' < "$VIEWER_KEY_FILE")
    if [ "${#key}" -lt 32 ]; then
        echo "proxy-secret: $VIEWER_KEY_FILE holds no key" >&2
        exit 1
    fi
fi
printf 'map $host $statement_key { default "%s"; }\n' "$key" > "${NGINX_CONF_D:-/etc/nginx/conf.d}/00-statement-key.conf"
if [ -n "$key" ]; then echo "proxy-secret: what Firefly is told of its viewer is signed"; else echo "proxy-secret: what Firefly is told of its viewer is not signed"; fi
