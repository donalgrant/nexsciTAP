#!/bin/sh
# The account page's own host name (security review of 12 December 2026, item 2).
# Run by nginx's image at start (/docker-entrypoint.d/31-aiab-account-host.sh),
# after the template is filled in.  It writes $account_host, which the service's
# own server reads:  empty, everything is as before;  a name (ACCOUNT_HOST), the
# account page and its API are served on that name only, and the service's host
# sends /account/ there, keeping /account/session (the browser's session,
# TAP/account.py) and /account/back/ (the way back after signing in).
#
# With a name, a server of its own for it:  the page, its API, the service's
# style and logos, and the notice;  anything else goes to the service's host.
# So no script of the service's host, Firefly's among them, shares an origin
# with the page that holds a person's sign-in.
set -eu
out="${NGINX_CONF_D:-/etc/nginx/conf.d}/00-account-host.conf"
host="$(printf '%s' "${ACCOUNT_HOST:-}" | tr -cd 'A-Za-z0-9.-')"
public="$(printf '%s' "${PUBLIC_HOST:-}" | tr -cd 'A-Za-z0-9.-')"
scheme="${PUBLIC_SCHEME:-https}"
# The people's pool's sign-in host and region (INSTANCES-DESIGN.md:  each instance has its own pool).
signin="$(printf '%s' "${SIGNIN_HOST:-}" | tr -cd 'A-Za-z0-9.-')"
region="$(printf '%s' "${COGNITO_REGION:-us-west-2}" | tr -cd 'a-z0-9-')"
if [ -z "$host" ]; then
    echo 'map $host $account_host { default ""; }' > "$out"
    echo "account-host: none"
    exit 0
fi
if [ -z "$public" ]; then
    echo "account-host: ACCOUNT_HOST without PUBLIC_HOST" >&2
    exit 1
fi
cat > "$out" <<EOF
map \$host \$account_host { default "$host"; }

server {
    listen 80;
    server_name $host;
    root /usr/share/nginx/aiab;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    add_header Referrer-Policy "no-referrer" always;
    ${HSTS_HEADER:-}

    location = /healthz { access_log off; return 200 "ok\n"; }
    location = / { return 301 $scheme://$host/account/; }
    location = /account { return 301 /account/; }
    location = /account/api {
        limit_except POST { deny all; }
        client_max_body_size 16k;
        proxy_pass http://127.0.0.1:8081;
        proxy_set_header X-Viewer-IP \$viewer_ip;
        proxy_set_header X-User \$door_user;
        proxy_set_header X-Groups \$door_groups;
        proxy_set_header X-Panel-Anonymous \$door_anonymous;
        proxy_set_header X-Proxy-Secret \$tap_secret;
        proxy_set_header Authorization "";
        proxy_set_header X-Portal-Groups "";
        proxy_set_header X-Portal-Statement "";
        proxy_set_header Host \$http_host;
    }
    location /account/back/ { return 301 $scheme://$public\$request_uri; }
    location = /account/session { return 404; }
    # The page holds a person's sign-in in its memory;  it runs no script but its own,
    # talks to nothing but this service and the people's pool, is never framed, sends
    # no referrer and is never kept.
    location /account/ {
        add_header Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self' https://$public https://cognito-idp.$region.amazonaws.com https://$signin; form-action 'self'; frame-ancestors 'none'; base-uri 'none'" always;
        add_header X-Frame-Options "DENY" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Referrer-Policy "no-referrer" always;
        add_header Cache-Control "no-store" always;
        ${HSTS_HEADER:-}
        try_files \$uri \$uri/index.html =404;
    }
    location /about/ { try_files \$uri =404; }
    location /workspace/brand/ {
        limit_except GET { deny all; }
        proxy_pass http://127.0.0.1:8081;
        proxy_set_header X-Viewer-IP \$viewer_ip;
        proxy_set_header X-User \$door_user;
        proxy_set_header X-Groups \$door_groups;
        proxy_set_header X-Panel-Anonymous \$door_anonymous;
        proxy_set_header X-Proxy-Secret \$tap_secret;
        proxy_set_header Authorization "";
        proxy_set_header X-Portal-Groups "";
        proxy_set_header X-Portal-Statement "";
        proxy_set_header Host \$http_host;
    }
    location = /workspace/banner.json {
        proxy_pass http://127.0.0.1:8081;
        proxy_set_header X-Viewer-IP \$viewer_ip;
        proxy_set_header X-User \$door_user;
        proxy_set_header X-Groups \$door_groups;
        proxy_set_header X-Panel-Anonymous \$door_anonymous;
        proxy_set_header X-Proxy-Secret \$tap_secret;
        proxy_set_header Authorization "";
        proxy_set_header X-Portal-Groups "";
        proxy_set_header X-Portal-Statement "";
        proxy_set_header Host \$http_host;
    }
    location / {
        add_header Cache-Control "no-store" always;
        return 301 $scheme://$public\$request_uri;
    }
}
EOF
echo "account-host: the account page is served on $host"
