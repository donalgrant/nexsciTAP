#!/bin/sh
# Run once while the proxy's image is built (Dockerfile.proxy), never in service.
#
# "nginx -t" reads the configuration and runs none of it, and nothing on a
# developer's machine runs njs.  A statement that could not be made would not
# stop the service:  everyone's private tables would just be gone from Firefly.
# So here nginx itself makes one, and is asked for one from inside as well,
# which it must refuse.  A fault fails the build.
set -eu
fail() { echo "statement check: $1" >&2; exit 1; }

# 1.  The script makes a statement in njs as it does in Node.
cat > /tmp/check.conf <<'CONF'
load_module /etc/nginx/modules/ngx_http_js_module.so;
pid /tmp/check.pid;
error_log /dev/stderr;
events {}
http {
    access_log off;
    js_import statement from /etc/nginx/njs/statement.js;
    js_set $viewer_statement statement.make;
    map $host $statement_key { default "only-for-the-check-at-build-time-000"; }
    map $host $from_inside { default "outside"; }
    map $host $portal_user { default "alice@example.edu"; }
    map $host $portal_groups { default "g,other_2"; }
    server { listen 127.0.0.1:8099; return 200 "$viewer_statement"; }
}
CONF
nginx -c /tmp/check.conf
sleep 1
got=$(curl -s http://127.0.0.1:8099/) || got=""
nginx -c /tmp/check.conf -s stop
sleep 1
echo "$got" | grep -Eq '^v1;alice@example\.edu;g,other_2;[0-9]{10};[0-9a-f]{64}$' || fail "njs made no statement"

# 2.  The service's own configuration, as it is made at start, with a stand-in for
# Firefly that says what it was told.  Everything here is inside the container, so
# whatever it calls itself, and by whichever of the container's addresses it comes
# and goes, it is told of no name and no statement.
echo only-for-the-check-at-build-time-000 > /tmp/check.key
env PUBLIC_HOST=svc.example.org HIPS_URL=https://hips.example.org/x PROXY_COOKIE_FLAGS='# none' \
    VIEWER_KEY_FILE=/tmp/check.key /docker-entrypoint.sh nginx -t
echo 'server { listen 127.0.0.1:8080; return 200 "[$http_x_forwarded_user|$http_x_forwarded_groups|$http_x_forwarded_statement|$http_x_origin_secret]"; }' \
    > /etc/nginx/conf.d/zz-check.conf
nginx
sleep 1
own=$(awk '$1 == "|--" { a = $2 }  $1 == "/32" && $2 == "host" && $3 == "LOCAL" { print a }' /proc/net/fib_trie | sort -u)
tried=0
for to in $own 127.0.0.2; do
    for from in $own 127.0.0.3; do
        got=$(curl -s --interface "$from" -H 'Host: svc.example.org' -H 'X-Viewer-IP: 131.215.1.1' \
                   -H 'X-User: alice@example.edu' -H 'X-Groups: g' -H 'X-Forwarded-User: alice@example.edu' \
                   -H 'X-Forwarded-Groups: g' -H 'X-Forwarded-Statement: v1;x' -H 'X-Origin-Secret: x' "http://$to/firefly/") \
            || { echo "statement check: no connection from $from to $to"; continue; }
        [ "$got" = "[|||]" ] || fail "a request from $from to $to was taken for one from outside: $got"
        tried=$((tried + 1))
    done
done
[ "$tried" -ge 2 ] || fail "no request from inside could be tried"
nginx -s stop
rm -f /tmp/check.conf /tmp/check.key /etc/nginx/conf.d/*.conf
echo "statement check: a statement is made, and none for a request from inside ($tried ways tried)"
