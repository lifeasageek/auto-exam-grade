#!/usr/bin/env bash
# Give scanned PDFs their dates and grade them through the running dashboard, as one job.
#
#   scripts/assign-sync.sh COURSE PDF=DATE [PDF=DATE ...]
#   scripts/assign-sync.sh 2026-software-security SCAN0005.PDF=2026-10-20 SCAN0002.PDF=2026-12-03
#
# It waits until the course has no job running, sets every PDF's date, starts one sync for
# those dates, waits for it and prints its summary. The work runs in the dashboard (so its
# progress bar shows it and corrections are kept as usual), never alongside another job.
# Several runs at once queue on a lock instead of racing each other.
#
# Environment: AUTOGRADE_URL (default http://127.0.0.1:8790), AUTOGRADE_PASSWORD_FILE
# (default data/.dashboard-password; skipped when the file is missing, i.e. no login),
# AUTOGRADE_WAIT (seconds to wait for a running job before giving up, default 3600).
set -euo pipefail

usage() { sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
[ $# -ge 2 ] || usage
course=$1; shift
url=${AUTOGRADE_URL:-http://127.0.0.1:8790}
pwfile=${AUTOGRADE_PASSWORD_FILE:-data/.dashboard-password}
max_wait=${AUTOGRADE_WAIT:-3600}
api="$url/api/course/$course"

pdfs=(); dates=()
for pair in "$@"; do
  [[ $pair == *=* ]] || { echo "not PDF=DATE: $pair" >&2; usage; }
  pdfs+=("${pair%%=*}"); dates+=("${pair#*=}")
done

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
jar=$tmp/cookies

# One run at a time per course. The lock is held by this process only (flock on fd 9),
# so a waiting run can never mistake itself for the run it waits on.
lock="${XDG_RUNTIME_DIR:-/tmp}/autograde-assign-sync-${course//\//_}.lock"
exec 9>"$lock"
if ! flock -n 9; then
  echo "another assign-sync for $course is running; waiting for it..." >&2
  flock 9
fi

if [ -f "$pwfile" ]; then
  code=$(curl -s -o /dev/null -w '%{http_code}' -c "$jar" \
         --data-urlencode "password=$(head -n1 "$pwfile")" "$url/login")
  [ "$code" = 303 ] || { echo "login failed (HTTP $code)" >&2; exit 1; }
fi

json() { python3 -c "import sys, json; d = json.load(sys.stdin); print($1)"; }
get_job() { curl -sf -b "$jar" "$api/job"; }
post() {  # post PATH JSON -> prints the body, fails on HTTP errors with the server's message
  local out code
  out=$(curl -s -b "$jar" -H 'Content-Type: application/json' -H "Origin: $url" \
        -w '\n%{http_code}' -X POST -d "$2" "$api/$1")
  code=${out##*$'\n'}; out=${out%$'\n'*}
  if [ "$code" != 200 ]; then echo "$out"; return 1; fi
  echo "$out"
}
wait_idle() {
  local waited=0
  while [ "$(get_job | json 'd["state"]')" = running ]; do
    [ "$waited" -lt "$max_wait" ] || { echo "a job is still running after ${max_wait}s; giving up" >&2; exit 1; }
    [ "$waited" -eq 0 ] && echo "waiting for the running job to finish..." >&2
    sleep 5; waited=$((waited + 5))
  done
}

wait_idle
for i in "${!pdfs[@]}"; do
  body=$(printf '{"pdf": "%s", "session": "%s"}' "${pdfs[$i]}" "${dates[$i]}")
  out=$(post assign "$body") || { echo "assign ${pdfs[$i]} -> ${dates[$i]} failed: $out" >&2; exit 1; }
  echo "${pdfs[$i]} -> ${dates[$i]}"
done

sessions=$(printf '"%s",' "${dates[@]}"); sessions="[${sessions%,}]"
for try in 1 2 3; do  # someone may start a job between our wait and our start: wait and retry
  if out=$(post sync "{\"sessions\": $sessions}"); then break; fi
  [ "$try" -lt 3 ] || { echo "could not start the sync: $out" >&2; exit 1; }
  wait_idle
done
id=$(echo "$out" | json 'd["job"]["id"]')
echo "sync started (job $id); grading..."

while :; do
  j=$(get_job)
  [ "$(echo "$j" | json 'd["state"]')" = running ] || break
  sleep 5
done
echo "$j" | json '"\n".join(["state: " + d["state"] + (" (" + d["error"] + ")" if d.get("error") else "")]
                           + ["  " + s for s in ((d.get("stats") or {}).get("summary") or [])])'
[ "$(echo "$j" | json 'd["state"]')" = done ]
