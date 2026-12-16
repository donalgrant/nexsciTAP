#!/bin/sh
# Run by nginx's image at start (/docker-entrypoint.d/), before nginx itself.
#
# Is a request from the load balancer, or from a program inside this task?  The
# proxy must know:  the one is believed about who is asking (CloudFront's door
# wrote it), and the other is not.  The containers of a task share one network,
# so a program in Firefly's reaches port 80 here by 127.0.0.1, by any other
# 127.x address, or by the task's own private address, and then comes from one of
# those.  Until 15 December 2026 only 127.0.0.1 was taken for inside, so by the
# others it could call itself anybody, the control panel among them.
#
# A connection can only be made from an address of the machine that makes it,
# so whatever comes from one of this task's own addresses is from inside, and
# nothing else is.  The kernel lists them in /proc/net/fib_trie.  This writes
# $from_inside, "inside" or "outside", which nginx.conf.template builds on.  If
# the list cannot be read, the proxy does not start.
set -eu
trie="${FIB_TRIE:-/proc/net/fib_trie}"
own=$(awk '$1 == "|--" { a = $2 }  $1 == "/32" && $2 == "host" && $3 == "LOCAL" { print a }' "$trie" \
      | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | sort -u) || true
case "
$own
" in
    *"
127.0.0.1
"*) ;;
    *) echo "own-addresses: $trie does not say which addresses are this task's own" >&2; exit 1;;
esac
{
    echo 'map "$remote_addr|$server_addr" $from_inside {'
    echo '    default "outside";'
    echo '    "~^127\." "inside";'
    echo '    "~^([^|]+)\|\1$" "inside";'           # from the very address it came to
    for a in $own; do
        printf '    "~^%s\\|" "inside";\n' "$(printf '%s' "$a" | sed 's/\./\\./g')"
    done
    echo '}'
} > "${NGINX_CONF_D:-/etc/nginx/conf.d}/00-own-addresses.conf"
echo "own-addresses: $(echo "$own" | wc -l | tr -d ' ') addresses are this task's own"
