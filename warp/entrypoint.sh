#!/bin/sh
# Register ONCE into /config (the volume; keys never leave this container or appear in logs). A rotate
# request from the bridge (a file in /ctl, a volume shared with the bridge) deletes the account,
# registers a fresh one, and restarts wireproxy. No docker socket, nothing published on the host.
# Guards: one rotate at a time, 10 minutes between attempts, 6 successful rotates per day (Europe/London).
set -eu
CTL=/ctl
CONFIG=/config
MIN_INTERVAL=${WARP_MIN_INTERVAL:-600}
MAX_PER_DAY=${WARP_MAX_PER_DAY:-6}
PROXY_PID=

sanitise() {
  printf '%s' "$1" | tr -cd 'A-Za-z0-9._-:' | cut -c1-40
}

read_field() {
  key=$1 default=$2
  if [ ! -f "$CTL/status.json" ]; then
    printf '%s' "$default"
    return
  fi
  v=$(sed -n "s/.*\"${key}\":[ ]*\"\\([^\"]*\\)\".*/\\1/p" "$CTL/status.json")
  if [ -z "$v" ]; then
    v=$(sed -n "s/.*\"${key}\":[ ]*\\(-\\{0,1\\}[0-9][0-9]*\\).*/\\1/p" "$CTL/status.json")
  fi
  printf '%s' "${v:-$default}"
}

write_status() {
  # args: state request reason. Optional flags SET_LAST_ATTEMPT / SET_LAST_ROTATE (the latter also bumps today's count).
  state=$1 req=$2 reason=$3
  day=$(date +%F)
  now=$(date +%s)
  last_rotate=$(read_field last_rotate 0)
  last_attempt=$(read_field last_attempt 0)
  count=$(read_field count_today 0)
  saved_day=$(read_field day "")
  if [ "$saved_day" != "$day" ]; then
    count=0
    saved_day=$day
  fi
  if [ -n "${SET_LAST_ATTEMPT:-}" ]; then
    last_attempt=$now
  fi
  if [ -n "${SET_LAST_ROTATE:-}" ]; then
    last_rotate=$now
    last_attempt=$now
    count=$((count + 1))
  fi
  umask 022
  printf '{"state":"%s","request":"%s","reason":"%s","last_rotate":%s,"last_attempt":%s,"day":"%s","count_today":%s,"updated":%s}\n' \
    "$(sanitise "$state")" "$(sanitise "$req")" "$(sanitise "$reason")" \
    "$last_rotate" "$last_attempt" "$saved_day" "$count" "$now" > "$CTL/status.json.tmp"
  mv "$CTL/status.json.tmp" "$CTL/status.json"
  SET_LAST_ATTEMPT=
  SET_LAST_ROTATE=
}

ensure_account() {
  cd "$CONFIG"
  [ -f wgcf-account.toml ] || wgcf register --accept-tos >/dev/null
  [ -f wgcf-profile.conf ] || wgcf generate >/dev/null
}

start_proxy() {
  { cat "$CONFIG/wgcf-profile.conf"; printf '\n[http]\nBindAddress = 0.0.0.0:8080\n'; } > /tmp/wireproxy.conf
  wireproxy -c /tmp/wireproxy.conf &
  PROXY_PID=$!
}

stop_proxy() {
  if [ -n "${PROXY_PID:-}" ]; then
    kill "$PROXY_PID" 2>/dev/null || true
    wait "$PROXY_PID" 2>/dev/null || true
    PROXY_PID=
  fi
  rm -f /tmp/wireproxy.conf
}

wait_healthy() {
  # Hard 40 s cap (curl timeouts used to stretch this past a minute).
  end=$(( $(date +%s) + 40 ))
  while [ "$(date +%s)" -lt "$end" ]; do
    sleep 3
    [ -n "${PROXY_PID:-}" ] && kill -0 "$PROXY_PID" 2>/dev/null || return 1
    if curl -fsS -m 5 -x http://127.0.0.1:8080 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -qE '^warp=(on|plus)$'; then
      return 0
    fi
  done
  echo "WARP tunnel did not come up in 40 s" >&2
  return 1
}

deny() {
  echo "WARP rotate denied ($1) request=$(sanitise "$2")" >&2
  write_status denied "$2" "$1"
}

rotate() {
  force=$1 req=$2 why=$3
  day=$(date +%F)
  now=$(date +%s)
  state=$(read_field state ready)
  if [ "$state" = "rotating" ]; then
    deny in-flight "$req"
    return 0
  fi
  last_attempt=$(read_field last_attempt 0)
  count=$(read_field count_today 0)
  saved_day=$(read_field day "")
  if [ "$saved_day" != "$day" ]; then
    count=0
  fi
  if [ "$force" != 1 ] && [ "$last_attempt" -gt 0 ]; then
    elapsed=$((now - last_attempt))
    if [ "$elapsed" -lt "$MIN_INTERVAL" ]; then
      deny too-soon "$req"
      return 0
    fi
  fi
  if [ "$force" != 1 ] && [ "$count" -ge "$MAX_PER_DAY" ]; then
    deny daily-cap "$req"
    return 0
  fi
  echo "WARP rotate starting why=$(sanitise "$why") force=$force count_today=$count" >&2
  SET_LAST_ATTEMPT=1
  write_status rotating "$req" "$why"
  stop_proxy
  rm -f "$CONFIG/wgcf-account.toml" "$CONFIG/wgcf-profile.conf"
  if ! ensure_account; then
    echo "WARP rotate failed: could not register a new account" >&2
    write_status failed "$req" "register-failed"
    return 1
  fi
  start_proxy
  if ! wait_healthy; then
    echo "WARP rotate failed: tunnel did not come up" >&2
    write_status failed "$req" "tunnel-failed"
    return 1
  fi
  SET_LAST_ROTATE=1
  write_status ready "$req" "$why"
  echo "WARP rotate ready count_today=$(read_field count_today 0)" >&2
}

handle_request() {
  force=0
  src=
  if [ -f "$CTL/force" ]; then
    force=1
    src=$CTL/force
  elif [ -f "$CTL/request" ]; then
    src=$CTL/request
  else
    return 0
  fi
  body=$(cat "$src" 2>/dev/null || true)
  rm -f "$CTL/request" "$CTL/force"
  req=$(printf '%s' "$body" | sed -n 's/.*"id":[ ]*"\([^"]*\)".*/\1/p' | head -1)
  why=$(printf '%s' "$body" | sed -n 's/.*"why":[ ]*"\([^"]*\)".*/\1/p' | head -1)
  req=$(sanitise "${req:-none}")
  why=$(sanitise "${why:-blocked}")
  rotate "$force" "$req" "$why" || true
}

shutdown() {
  stop_proxy
  exit 0
}
trap shutdown TERM INT

mkdir -p "$CTL"
ensure_account
start_proxy
if ! wait_healthy; then
  echo "WARP tunnel did not come up in 40 s; restarting" >&2
  stop_proxy
  exit 1
fi
write_status ready "" "startup"

while true; do
  handle_request
  if [ -z "${PROXY_PID:-}" ] || ! kill -0 "$PROXY_PID" 2>/dev/null; then
    echo "wireproxy exited; leaving so compose can restart" >&2
    exit 1
  fi
  sleep 1
done
