#!/usr/bin/env bash
# Put every region on its own subdomain (rgv.jafo.live, austin.jafo.live, ...) — hub only.
#
#   sudo bash scripts/region-domains.sh            # check DNS, add names to nginx, expand the TLS cert
#   sudo bash scripts/region-domains.sh --dry-run  # show what it would do
#
# Needs DNS first: a wildcard A record  *.jafo.live -> this server (or one A record per region).
# Re-run after adding a region. Then set JAFO_REGION_DOMAIN=jafo.live (and later
# JAFO_REGION_REDIRECT=1) in /home/ubuntu/jafo/.env and restart jafo-web. See pi/web/regionhost.py.
set -euo pipefail
DOMAIN="${JAFO_REGION_DOMAIN:-jafo.live}"
DB="${JAFO_DB:-/var/jafo/jafo.db}"
SITE="/etc/nginx/sites-enabled/${DOMAIN}"
DRY=0; [[ "${1:-}" == "--dry-run" ]] && DRY=1

me=$(curl -s4 --max-time 5 https://ifconfig.me || true)
apex=$(dig +short A "$DOMAIN" | tail -1)
echo "server ${me:-?}  ${DOMAIN} -> ${apex:-?}"

names=()
for slug in $(sqlite3 "$DB" "SELECT slug FROM regions WHERE slug IS NOT NULL ORDER BY id"); do
  host="${slug}.${DOMAIN}"
  ip=$(dig +short A "$host" | tail -1)
  if [[ -n "$ip" && ( "$ip" == "$apex" || "$ip" == "$me" ) ]]; then
    echo "  ok   $host -> $ip"; names+=("$host")
  else
    echo "  SKIP $host (DNS: ${ip:-none}) — add the record at the DNS host first"
  fi
done
[[ ${#names[@]} -eq 0 ]] && { echo "No region names resolve here yet. Nothing to do."; exit 1; }

# 1. nginx: list each name on the jafo.live server blocks (443 + the port-80 redirect block)
for host in "${names[@]}"; do
  if grep -q "server_name .*[[:space:]]${host}[ ;]" "$SITE"; then continue; fi
  echo "nginx: add $host"
  [[ $DRY -eq 1 ]] || sed -i -E "s/(server_name ${DOMAIN//./\\.} www\.${DOMAIN//./\\.})/\1 ${host}/" "$SITE"
done
if [[ $DRY -eq 0 ]]; then nginx -t && systemctl reload nginx; fi

# 2. TLS: expand the existing certificate to cover them (HTTP-01, no DNS API needed)
args=(-d "$DOMAIN" -d "www.${DOMAIN}"); for h in "${names[@]}"; do args+=(-d "$h"); done
echo "certbot --nginx --cert-name ${DOMAIN} --expand ${args[*]}"
[[ $DRY -eq 1 ]] || certbot --nginx --cert-name "$DOMAIN" --expand --non-interactive --redirect "${args[@]}"

if [[ $DRY -eq 0 ]]; then
  for h in "${names[@]}"; do printf '  https://%s/ -> %s\n' "$h" "$(curl -s -o /dev/null -w '%{http_code}' "https://$h/")"; done
fi
echo "Next: JAFO_REGION_DOMAIN=${DOMAIN} in /home/ubuntu/jafo/.env, then sudo systemctl restart jafo-web"
