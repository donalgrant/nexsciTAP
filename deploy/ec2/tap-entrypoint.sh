#!/bin/bash
# Configure and start the TAP service.
#
#   PUBLIC_URL      base URL clients use, no trailing slash  (http://host)
#   CATALOG_PREFIX  where the Parquet catalogs live          (s3://bucket/catalogs/)
#   TABLES          space-separated  name=relative/glob      (allwise=allwise_k0_8/*.parquet ...)
#                   Optional when DISCOVER is on; use it to give a folder a different table name.
#   DISCOVER        "true" (default) serves every folder of Parquet files under
#                   CATALOG_PREFIX as a table named after the folder, and keeps
#                   looking, so a folder uploaded later appears without a restart
#   DISCOVER_INTERVAL  seconds between looks (default 300)
#   AWS_REGION      region of the bucket
#   DATA_ROLE_ARN, DATA_ROLE_EXTERNAL_ID   a role to take for everything done in AWS here,
#                   and the secret that taking it needs (data_credentials.py).  Both or
#                   neither;  with neither, the container's own role is used as it is
#   PROXY_SECRET_FILE  where to write a secret only the proxy in front sends;  the
#                   server then refuses any request without it (unset:  none asked)
#   VIEWER_KEY_FILE where to write the key with which that proxy signs who a portal's viewer
#                   is;  the server then believes nothing else a portal says of them (unset:
#                   the portal's word is taken)
#   DUCKDB_MEMORY, DUCKDB_THREADS   per-query limits.  Every request in progress may
#                   use DUCKDB_MEMORY, so the container needs about that times
#                   the number of heavy queries expected at once
#   DUCKDB_TEMP     disk one query may use for work that does not fit in memory (default 4GB)
#   TAP_PORT        port to listen on (default 80)
#   HTTP_HOSTS      other names the service answers under, e.g. localhost
#   MAX_REQUESTS    requests handled at once (default 12)
#   QUERY_TIMEOUT   seconds before a query is cancelled (default 300; 0 = never)
#   MAXREC_LIMIT    most rows one query may return (default 2000000; 0 = no limit)
#   CLIENT_LIMIT    requests one client may have in progress at once (default 0 = no limit)
#   CLIENT_HEADER   header in which the proxy in front names the client; without it
#                   the client is the address the connection comes from
#   ASYNC_LIMIT, ASYNC_CLIENT_LIMIT   async jobs running at once, in all and
#                   for one client (default 0 = no limit)
#   UNLIMITED_CLIENTS  comma-separated clients the per-client limits skip
#   SHARED_CLIENTS  comma-separated clients that stand for many users (a portal in the
#                   same task);  SHARED_CLIENT_LIMIT and SHARED_ASYNC_LIMIT are their limits,
#                   SHARED_USER_LIMIT and SHARED_USER_ASYNC_LIMIT those of one of their users
#   UPLOAD_URLS     hosts an upload by URL may name:  none (default), any, or a list
#   TOTAL_LIMIT     requests in progress from all clients together (default 0 = no limit);  keep it
#                   below MAX_REQUESTS, past which requests wait unanswered
#   STOP_ABANDONED  on (default) stops a sync query whose client has closed the connection
#   STORE_KEEPER    the panel's store keeper (a Lambda function), which writes this task's public
#                   address and the account page's tokens and sessions;  with it, ADDRESS_STORE is
#                   only a fallback the task is not allowed to write
#   ADDRESS_STORE   ARN of the CloudFront key-value store where this task writes its public address,
#                   so that the portal's fetches of image files are let in (default: none)
#   TOTAL_VOLUME_LIMIT  what all clients together may be sent in a day (default 0 = no limit);
#                   over it every request is answered 503 until the day has passed
#   TAP_RESULT_BYTES  the most one result may be, written like 4GB (default: no limit)
#   VOLUME_LIMIT    what one client may be sent in a day, written like 20GB (default 0 = no
#                   limit);  SHARED_VOLUME_LIMIT is the same for the shared clients together
#   BANNER          on (default) shows the notice the control panel keeps in
#                   <CATALOG_PREFIX>_banner.json;  BANNER_INTERVAL is seconds between looks (60)
#   WORK_RETENTION_DAYS  days results and uploads are kept in /work (default 7; 0 = for ever)
set -euo pipefail

: "${PUBLIC_URL:?}" "${CATALOG_PREFIX:?}"
TABLES="${TABLES:-}"
DISCOVER="${DISCOVER:-true}"
DISCOVER_INTERVAL="${DISCOVER_INTERVAL:-300}"
if [ -z "$TABLES" ] && [ "$DISCOVER" != "true" ]; then
    echo "Set TABLES, or leave DISCOVER on." >&2; exit 1
fi
AWS_REGION="${AWS_REGION:-us-west-2}"
if [ -n "${DATA_ROLE_ARN:-}" ] && [ -z "${DATA_ROLE_EXTERNAL_ID:-}" ]; then
    echo "DATA_ROLE_ARN is set without DATA_ROLE_EXTERNAL_ID:  set both, or neither." >&2; exit 1
fi
if [ -z "${DATA_ROLE_ARN:-}" ] && [ -n "${DATA_ROLE_EXTERNAL_ID:-}" ]; then
    echo "DATA_ROLE_EXTERNAL_ID is set without DATA_ROLE_ARN:  set both, or neither." >&2; exit 1
fi
DUCKDB_MEMORY="${DUCKDB_MEMORY:-2GB}"
DUCKDB_THREADS="${DUCKDB_THREADS:-2}"

sed -i -e "s|__DUCKDB_MEMORY__|${DUCKDB_MEMORY}|" -e "s|__DUCKDB_TEMP__|${DUCKDB_TEMP:-4GB}|" \
       -e "s|__DUCKDB_THREADS__|${DUCKDB_THREADS}|" /opt/tap/s3_init.sql

sed -e "s|__PUBLIC_URL__|${PUBLIC_URL}|" -e "s|__CATALOG_PREFIX__|${CATALOG_PREFIX}|" \
    -e "s|__HTTP_HOSTS__|${HTTP_HOSTS:-}|" \
    -e "s|__QUERY_TIMEOUT__|${QUERY_TIMEOUT:-300}|" -e "s|__MAXREC_LIMIT__|${MAXREC_LIMIT:-2000000}|" \
    -e "s|__CLIENT_HEADER__|${CLIENT_HEADER:-}|" -e "s|__CLIENT_LIMIT__|${CLIENT_LIMIT:-0}|" \
    -e "s|__ASYNC_LIMIT__|${ASYNC_LIMIT:-0}|" -e "s|__ASYNC_CLIENT_LIMIT__|${ASYNC_CLIENT_LIMIT:-0}|" \
    -e "s|__UNLIMITED_CLIENTS__|${UNLIMITED_CLIENTS:-}|" -e "s|__USER_HEADER__|${USER_HEADER:-}|" \
    -e "s|__SHARED_CLIENTS__|${SHARED_CLIENTS:-}|" -e "s|__SHARED_CLIENT_LIMIT__|${SHARED_CLIENT_LIMIT:-0}|" \
    -e "s|__SHARED_USER_LIMIT__|${SHARED_USER_LIMIT:-0}|" -e "s|__SHARED_USER_ASYNC_LIMIT__|${SHARED_USER_ASYNC_LIMIT:-0}|" \
    -e "s|__SHARED_ASYNC_LIMIT__|${SHARED_ASYNC_LIMIT:-0}|" -e "s|__UPLOAD_URLS__|${UPLOAD_URLS:-none}|" \
    -e "s|__VOLUME_LIMIT__|${VOLUME_LIMIT:-0}|" -e "s|__SHARED_VOLUME_LIMIT__|${SHARED_VOLUME_LIMIT:-0}|" \
    -e "s|__TOTAL_VOLUME_LIMIT__|${TOTAL_VOLUME_LIMIT:-0}|" \
    -e "s|__TOTAL_LIMIT__|${TOTAL_LIMIT:-0}|" -e "s|__STOP_ABANDONED__|${STOP_ABANDONED:-on}|" \
    /opt/tap/TAP.conf.template > /opt/tap/TAP.conf

args=()
for t in ${TABLES}; do
    args+=(--table "${t%%=*}=${CATALOG_PREFIX}${t#*=}")
done

export HOME=/var/lib/tap TAP_HOME=/var/lib/tap

as_tap() { setpriv --reuid www-data --regid www-data --init-groups "$@"; }
mkdir -p /var/lib/tap/tmp
chown -R www-data:www-data /var/lib/tap

# The data role (DATA_ROLE_ARN).  The task's own role, which Firefly beside this
# container can have as well, may read no catalog;  this container takes one that
# may, in one place (data_credentials.py), and everything after finds it in a file.
# From here on the secret and the address of the task's own credentials are
# variables of this shell only, so nothing it starts has them in its environment,
# the server least of all.  The one script that needs them is given them by name,
# as root, with a home and a Python of its own:  /var/lib/tap is the service's
# user's to write, and root must run nothing from there.
data_credentials=
if [ -n "${DATA_ROLE_ARN:-}" ]; then
    data_credentials=/var/lib/tap/data-credentials.json
    data_role=$DATA_ROLE_ARN
    data_role_secret=$DATA_ROLE_EXTERNAL_ID
    task_credentials=${AWS_CONTAINER_CREDENTIALS_RELATIVE_URI:-}
    unset DATA_ROLE_ARN DATA_ROLE_EXTERNAL_ID AWS_CONTAINER_CREDENTIALS_RELATIVE_URI
    take_data_role() {
        HOME=/root AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null AWS_REGION="$AWS_REGION" \
        DATA_ROLE_ARN="$data_role" DATA_ROLE_EXTERNAL_ID="$data_role_secret" \
        AWS_CONTAINER_CREDENTIALS_RELATIVE_URI="$task_credentials" \
            python -I /opt/tap/data_credentials.py "$data_credentials" "$@"
    }
    # Tried for a minute:  a role just made or changed is not known everywhere at once.
    take_data_role 60 || { echo "The data role could not be taken, so there is nothing to serve;  stopping." >&2; exit 1; }
    export AWS_CONFIG_FILE=/opt/tap/aws-config
fi

# The S3 credentials are resolved here, not in each request (see
# refresh_secret.py), and again every few minutes since they are temporary.
# A failure after the start leaves the last ones in use.
refresh_secret() {
    as_tap python /opt/tap/refresh_secret.py /var/lib/tap/secrets "${AWS_REGION}" ${data_credentials:+"$data_credentials"}
}
refresh_secret
( while sleep 300; do
      if [ -n "$data_credentials" ]; then
          take_data_role || echo "WARNING: could not take the data role again;  its last credentials stay in use" >&2
      fi
      refresh_secret || echo "WARNING: could not refresh the S3 credentials" >&2
  done ) &

if [ "$DISCOVER" = "true" ]; then
    args+=(--discover "${CATALOG_PREFIX}" --require-column hpx29)
fi

build_catalog() {
    as_tap python /opt/nexsciTAP/tools/make_duckdb_catalog.py --db /var/lib/tap/catalog.duckdb \
           --init-sql-file /opt/tap/s3_init.sql "${args[@]}" "$@"
}

# The first build must succeed.  After that the catalog is rebuilt whenever
# the folders or their files change; each request opens the catalog file
# afresh, and the file is replaced in one step, so no restart is involved.
build_catalog
if [ "$DISCOVER" = "true" ]; then
    # Every DISCOVER_INTERVAL seconds the catalog is made again if anything
    # changed, which reads every file's footer and takes half a minute.  When
    # a query has met a table whose files are gone and left the flag
    # (TAP/duckdbsupport.py), only such tables are taken out of the catalog,
    # at once, which takes a second or two (seen 11 December 2026:  making
    # the whole catalog kept that query waiting 43 s).
    ( waited=0
      while sleep 2; do
          waited=$((waited + 2))
          if [ -e /var/lib/tap/catalog.duckdb.refresh ]; then
              rm -f /var/lib/tap/catalog.duckdb.refresh
              build_catalog --drop-missing || echo "WARNING: could not take a removed table out of the table list" >&2
          fi
          if [ "$waited" -ge "$DISCOVER_INTERVAL" ]; then
              waited=0
              build_catalog --if-changed || echo "WARNING: could not refresh the table list" >&2
          fi
      done ) &
fi

# /work may be a network file system shared with other copies of this
# container, already holding other jobs: own the top of it, not every file.
mkdir -p /work/TAP
chown www-data:www-data /work /work/TAP 2>/dev/null || true

# Maps of where on the sky each table has data, for the front page and Firefly
# (tools/make_coverage.py).  Kept in the work area, so one copy of this container
# makes each, once for each set of a table's files.  It looks every minute, reads
# a column of a table that has no map yet, and never holds anything else up.
if [ "${COVERAGE:-on}" = "on" ]; then
    ( while true; do
          as_tap nice -n 19 python /opt/nexsciTAP/tools/make_coverage.py --db /var/lib/tap/catalog.duckdb \
                 --init-sql-file /opt/tap/s3_init.sql --out /work/TAP/.coverage || true
          sleep 60
      done ) &
fi

# The administrator's notice to users, if the control panel has set one, is
# copied from the catalog bucket to the work area, where the pages fetch it
# (banner.py).  Every copy of the container does this, to the same file.
if [ "${BANNER:-on}" = "on" ] && [ "${CATALOG_PREFIX#s3://}" != "$CATALOG_PREFIX" ]; then
    as_tap python /opt/tap/banner.py "${CATALOG_PREFIX}" /work/banner.json "${BANNER_INTERVAL:-60}" &
fi

# The instance's look (INSTANCES-DESIGN.md), if its control panel has set one:  <CATALOG_PREFIX>_brand/,
# checked and copied to the work area, where the pages' brand.js fetches it (brand.py).
if [ "${BRAND:-on}" = "on" ] && [ "${CATALOG_PREFIX#s3://}" != "$CATALOG_PREFIX" ]; then
    as_tap python /opt/tap/brand.py "${CATALOG_PREFIX}" /work/brand "${BANNER_INTERVAL:-60}" &
fi

# The portal beside this service fetches image files through the service's
# public name, from this task's own address:  tell the address check what
# that is (register_address.py).
# With a store keeper (STORE_KEEPER) the keeper writes it, and this task may not.
if [ -n "${STORE_KEEPER:-}" ]; then
    as_tap python /opt/tap/register_address.py --keeper "${STORE_KEEPER}" 300 &
elif [ -n "${ADDRESS_STORE:-}" ]; then
    as_tap python /opt/tap/register_address.py "${ADDRESS_STORE}" 300 &
fi

# Jobs older than the retention period are removed, here because nothing
# else would: results in a shared work area outlive the container.  Every
# copy does this; removing what another already removed is harmless.
WORK_RETENTION_DAYS="${WORK_RETENTION_DAYS:-7}"
if [ "$WORK_RETENTION_DAYS" -gt 0 ]; then
    ( while true; do
          as_tap find /work/TAP -mindepth 1 -maxdepth 1 -type d -name 'tap_*' \
                 -mtime "+${WORK_RETENTION_DAYS}" -exec rm -rf {} + 2>/dev/null || true
          # A request killed outright (its time or memory limit) leaves its
          # own spill directory behind.  No request lives two hours.
          as_tap find /var/lib/tap/tmp -mindepth 1 -maxdepth 1 -type d -name 'q[0-9]*' \
                 -mmin +120 -exec rm -rf {} + 2>/dev/null || true
          # Pictures of images kept by TAP/preview.py are made again when asked for.
          as_tap find /work/TAP/.previews -type f -mtime +30 -delete 2>/dev/null || true
          sleep 3600
      done ) &
fi

# A secret only the proxy beside this server sends it, made fresh for each start
# (security review of 12 December 2026, item 4):  Firefly, in the same task,
# could otherwise ask the server's port directly, as the portal with nobody
# named.  The file is in a volume the proxy's container has and Firefly's does
# not;  the server refuses a request without it.  Unset:  nothing is asked.
if [ -n "${PROXY_SECRET_FILE:-}" ]; then
    ( umask 077; python -c 'import secrets; print(secrets.token_urlsafe(32))' > "${PROXY_SECRET_FILE}.new" )
    mv -f "${PROXY_SECRET_FILE}.new" "${PROXY_SECRET_FILE}"
fi

# And a key of its own for the proxy's word on who Firefly's viewer is
# (deploy/fargate/njs/statement.js, TAP/statement.py), in the same volume.  The
# secret above is sent with every request;  this one is never sent.
if [ -n "${VIEWER_KEY_FILE:-}" ]; then
    ( umask 077; python -c 'import secrets; print(secrets.token_urlsafe(32))' > "${VIEWER_KEY_FILE}.new" )
    mv -f "${VIEWER_KEY_FILE}.new" "${VIEWER_KEY_FILE}"
fi

# One pre-loaded process that forks per request (TAP/forkserver.py).
cd /opt/nexsciTAP
exec python -m TAP.forkserver --conf /opt/tap/TAP.conf --host 0.0.0.0 --port "${TAP_PORT:-80}" \
     --user www-data --max-children "${MAX_REQUESTS:-12}"
