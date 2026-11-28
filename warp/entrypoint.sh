#!/bin/sh
# Register ONCE (account files live in the /config volume; repeated registrations get rate-limited), then serve.
set -eu
cd /config
[ -f wgcf-account.toml ] || wgcf register --accept-tos >/dev/null
[ -f wgcf-profile.conf ] || wgcf generate >/dev/null
{ cat wgcf-profile.conf; printf '\n[http]\nBindAddress = 0.0.0.0:8080\n'; } > /tmp/wireproxy.conf
wireproxy -c /tmp/wireproxy.conf &
pid=$!
# A tunnel started right after registering sometimes never completes its handshake. Verify it, and exit (compose restarts
# us, which fixes it) rather than serve a dead proxy; the bridge then speaks a WARP error instead of falling back to direct.
for i in 1 2 3 4 5 6 7 8; do
  sleep 5
  kill -0 "$pid" 2>/dev/null || exit 1
  curl -fsS -m 8 -x http://127.0.0.1:8080 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -qE '^warp=(on|plus)$' && break
  [ "$i" = 8 ] && { echo "WARP tunnel did not come up in 40 s; restarting" >&2; kill "$pid"; exit 1; }
done
wait "$pid"
