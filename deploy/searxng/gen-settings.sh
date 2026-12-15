#!/bin/sh
# Render SearXNG's runtime settings.yml = committed base config + an optional
# `outgoing.proxies` block built from the git-ignored secret proxy list.
#
# Inputs (read-only):
#   /in/settings.base.yml   committed base config (no secrets)
#   /secrets/proxies.txt     optional secret list (host:port[:user:pass])
# Output:
#   /out/settings.yml        what the SearXNG container actually loads
#
# Fail-open by design: a missing, empty, unreadable or fully-malformed proxy
# file just means no proxy block is written and SearXNG runs with direct egress.
set -eu

BASE="/in/settings.base.yml"
SECRET="/secrets/proxies.txt"
OUT="/out/settings.yml"

mkdir -p /out
cp "$BASE" "$OUT"

if [ ! -f "$SECRET" ]; then
  echo "gen-settings: no proxy file at $SECRET; SearXNG egress stays direct"
  exit 0
fi

# Build the proxy URL list. One line per proxy, tolerant of blank/# lines and
# the Webshare host:port:user:pass format as well as plain host:port.
urls=""
count=0
bad=0
while IFS= read -r line || [ -n "$line" ]; do
  # trim surrounding whitespace / CR
  line=$(printf '%s' "$line" | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
  [ -z "$line" ] && continue
  case "$line" in \#*) continue ;; esac

  # Strip any scheme; we always emit http:// proxies.
  line=${line#*://}

  host=""; port=""; user=""; pass=""
  case "$line" in
    *@*)
      creds=${line%@*}
      hostpart=${line##*@}
      user=${creds%%:*}
      case "$creds" in *:*) pass=${creds#*:} ;; esac
      host=${hostpart%%:*}
      port=${hostpart#*:}; port=${port%%:*}
      ;;
    *)
      # count colons
      n=$(printf '%s' "$line" | tr -cd ':' | wc -c)
      host=$(printf '%s' "$line" | cut -d: -f1)
      port=$(printf '%s' "$line" | cut -d: -f2)
      if [ "$n" -ge 3 ]; then
        user=$(printf '%s' "$line" | cut -d: -f3)
        pass=$(printf '%s' "$line" | cut -d: -f4-)
      fi
      ;;
  esac

  # Validate: host non-empty, port numeric 1..65535.
  case "$port" in ''|*[!0-9]*) bad=$((bad+1)); continue ;; esac
  if [ -z "$host" ] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
    bad=$((bad+1)); continue
  fi

  auth=""
  if [ -n "$user" ]; then
    auth="$user"
    [ -n "$pass" ] && auth="$user:$pass"
    auth="$auth@"
  fi
  urls="$urls      - http://$auth$host:$port
"
  count=$((count+1))
done < "$SECRET"

[ "$bad" -gt 0 ] && echo "gen-settings: skipped $bad malformed proxy line(s)"

if [ "$count" -eq 0 ]; then
  echo "gen-settings: no usable proxies; SearXNG egress stays direct"
  exit 0
fi

# Append the outgoing proxy block. SearXNG rotates the list across requests.
cat >> "$OUT" <<EOF

outgoing:
  proxies:
    "all://":
$urls
EOF

echo "gen-settings: wrote $count proxy(ies) into SearXNG outgoing config"
