#!/usr/bin/env bash
set -euo pipefail

hub="__HUB_URL__"
api_key="__API_KEY__"
root="$(pwd -P)"
name="$(basename "$root" | tr -c 'A-Za-z0-9._\n-' '-')"
allow="exec,read,write"

while [ $# -gt 0 ]; do
  case "$1" in
    --name) name="$2"; shift 2 ;;
    --allow) allow="$2"; shift 2 ;;
    --read-only) allow="read"; shift ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

work="$(mktemp -d)"
token=""
fingerprint_file="$work/fingerprint"
fingerprint_pid=""
# Background helpers (jobs and the fingerprint loop) each lead their own process
# group, so unplugging can signal them together with everything they started.
bg_pids=""
poll_pid=""
child_pid=""

alive_pids() {
  local pid alive=""
  for pid in $bg_pids; do
    if kill -0 "$pid" 2>/dev/null; then alive="$alive $pid"; fi
  done
  printf '%s' "$alive"
}

# start_group CMD...: run CMD in the background in its own process group.
start_group() {
  set -m
  "$@" &
  local pid=$!
  set +m
  bg_pids="$(alive_pids) $pid"
  last_pid="$pid"
}

stop_background() {
  local pid tries=0
  if [ -n "$poll_pid" ]; then kill -TERM "$poll_pid" 2>/dev/null || true; fi
  for pid in $bg_pids; do
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
  done
  # Give them up to ~3 s to exit, then force.
  while [ -n "$(alive_pids)" ] && [ "$tries" -lt 30 ]; do
    sleep 0.1
    tries=$((tries + 1))
  done
  for pid in $(alive_pids); do
    kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null || true
  done
}

unplug() {
  trap '' INT TERM
  stop_background
  if [ -n "$token" ]; then
    curl -sS -m 10 -o /dev/null -X DELETE -H "Authorization: Bearer $token" "$hub/components/$name" || true
    echo "Unplugged $name from the motherboard."
  fi
  rm -rf "$work"
}
trap unplug EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

hash_stdin() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 | cut -d' ' -f1
  elif command -v md5sum >/dev/null 2>&1; then md5sum | cut -d' ' -f1
  else cksum | tr ' ' '-'
  fi
}

# Cheap content fingerprint; the motherboard flags the component's summary as
# stale when it changes.
compute_fingerprint() {
  if git -C "$root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    {
      git -C "$root" rev-parse --verify -q HEAD 2>/dev/null || echo "no-commits"
      git -C "$root" status --porcelain 2>/dev/null || true
      { git -C "$root" diff HEAD --no-ext-diff --no-color 2>/dev/null || true; } | head -c 2000000
    } | hash_stdin | sed 's/^/git:/' || true
  else
    { find "$root" -maxdepth 3 -type f -not -path '*/.git/*' -printf '%P %s %T@\n' 2>/dev/null || true; } \
      | sort | head -n 5000 | hash_stdin | sed 's/^/fs:/' || true
  fi
}

refresh_fingerprint() {
  local value
  value="$(compute_fingerprint 2>/dev/null || true)"
  if [ -n "$value" ]; then
    printf '%s' "$value" > "$fingerprint_file.tmp" && mv -f "$fingerprint_file.tmp" "$fingerprint_file"
  fi
}

current_fingerprint() {
  cat "$fingerprint_file" 2>/dev/null || true
}

register_component() {
  local code previous_token
  previous_token="$token"
  token=""
  while [ -z "$token" ]; do
    code="$(curl -sS -o "$work/register-response" -w '%{http_code}' -X POST \
      -H "Authorization: Bearer $api_key" \
      -H "X-Component-Name: $name" \
      -H "X-Component-Root: $root" \
      -H "X-Component-Allow: $allow" \
      -H "X-Component-Previous-Token: $previous_token" \
      -H "X-Component-Fingerprint: $(current_fingerprint)" \
      "$hub/components" 2>/dev/null || echo 000)"
    case "$code" in
      201)
        token="$(cat "$work/register-response")"
        echo "Connected $root to the motherboard as '$name' (allows: $allow)."
        ;;
      409)
        echo "Component '$name' is already registered; retrying shortly." >&2
        sleep 3
        ;;
      400 | 401 | 403)
        echo "Motherboard rejected component '$name' (HTTP $code). Check its name, permissions, and API key." >&2
        exit 1
        ;;
      *)
        echo "Motherboard unavailable (HTTP $code); reconnecting shortly." >&2
        sleep 3
        ;;
    esac
  done
}

header() {
  grep -i "^$1:" "$job/headers" | head -n 1 | cut -d' ' -f2- | tr -d '\r' || true
}

resolve() {
  local path
  path="$(printf '%b' "${1//%/\\x}")"
  case "$path" in
    /*) printf '%s' "$path" ;;
    *) printf '%s/%s' "$root" "$path" ;;
  esac
}

resolve_workspace_path() {
  local candidate
  candidate="$(realpath -m -- "$(resolve "$1")")"
  case "$candidate" in
    "$root"|"$root"/*)
      local resolved
      resolved="$(realpath -e -- "$candidate" 2>/dev/null || true)"
      if [[ -n "$resolved" && ( "$resolved" == "$root" || "$resolved" == "$root"/* ) ]]; then printf '%s' "$resolved"; else return 1; fi
      ;;
    *) return 1 ;;
  esac
}

report() {
  curl -sS -o /dev/null -X POST \
    -H "Authorization: Bearer $token" \
    -H "X-Job-Status: $2" \
    -H "Content-Type: application/octet-stream" \
    --data-binary "@$job/output" \
    "$hub/components/$name/jobs/$1" || true
}

allowed() {
  case ",$allow," in *",$1,"*) return 0 ;; *) return 1 ;; esac
}

run_job() {
  # Each job owns $job, so several jobs can run concurrently.
  local job="$1" id kind path timeout status
  id="$(header X-Job-Id)"
  kind="$(header X-Job-Kind)"
  path="$(resolve "$(header X-Job-Path)")"
  timeout="$(header X-Job-Timeout)"
  : > "$job/output"
  if ! allowed "$kind" && ! { [[ "$kind" == "list" ]] && allowed "read"; }; then
    echo "$kind is not allowed by this component" > "$job/output"
    report "$id" 126
    return
  fi
  status=0
  case "$kind" in
    exec)
      # Run in the background and wait, so a TERM for this job runs its trap
      # at once and forwards the signal (timeout puts the command in its own
      # process group, which a group kill of this job would not reach).
      # Commands reach hub services such as the web app proxy with these.
      export MOTHERBOARD_URL="$hub" MOTHERBOARD_TOKEN="$token"
      if command -v timeout >/dev/null 2>&1; then
        (cd "$root" && exec timeout "$timeout" bash "$job/body") < /dev/null > "$job/output" 2>&1 &
      else
        (cd "$root" && exec bash "$job/body") < /dev/null > "$job/output" 2>&1 &
      fi
      child_pid=$!
      wait "$child_pid" || status=$?
      child_pid=""
      ;;
    read)
      path="$(resolve_workspace_path "$(header X-Job-Path)")" || { echo "Path escapes the connected workspace" > "$job/output"; report "$id" 126; return; }
      cat -- "$path" > "$job/output" 2> "$job/error" || { status=$?; mv "$job/error" "$job/output"; }
      ;;
    list)
      path="$(resolve_workspace_path "$(header X-Job-Path)")" || { echo "Path escapes the connected workspace" > "$job/output"; report "$id" 126; return; }
      find "$path" -maxdepth 2 -type f -print 2> "$job/error" | awk 'NR <= 200' > "$job/output" || { status=$?; mv "$job/error" "$job/output"; }
      ;;
    write)
      { mkdir -p -- "$(dirname -- "$path")" && cp -- "$job/body" "$path"; } > "$job/output" 2>&1 || status=$?
      ;;
    *)
      echo "Unknown job kind: $kind" > "$job/output"
      status=127
      ;;
  esac
  echo "$(date '+%H:%M:%S') $kind -> $status"
  report "$id" "$status"
}

job_main() {
  set +m
  trap 'if [ -n "$child_pid" ]; then kill -TERM "$child_pid" 2>/dev/null || true; fi; exit 143' TERM INT
  run_job "$1"
  rm -rf "$1"
}

fingerprint_main() {
  set +m
  trap 'exit 143' TERM INT
  while kill -0 "$$" 2>/dev/null; do
    refresh_fingerprint
    sleep 60 &
    wait $! || true
  done
}

# Compute the fingerprint in the background (now, then every 60 s) so startup and
# polling never wait on it; the loop exits on its own if this connector dies
# without running its EXIT trap.
last_pid=""
start_group fingerprint_main
fingerprint_pid="$last_pid"

register_component
echo "Press Ctrl-C to unplug."

while true; do
  # Poll in the background and wait, so Ctrl-C/TERM unplug immediately instead
  # of after the long poll.
  rm -f "$work/code"
  curl -sS -o "$work/body" -D "$work/headers" -w '%{http_code}' \
    -H "Authorization: Bearer $token" \
    -H "X-Component-Fingerprint: $(current_fingerprint)" \
    "$hub/components/$name/jobs/next" > "$work/code" 2>/dev/null &
  poll_pid=$!
  wait "$poll_pid" || true
  poll_pid=""
  code="$(cat "$work/code" 2>/dev/null || true)"
  if [ -z "$code" ]; then code=000; fi
  case "$code" in
    200)
      job="$(mktemp -d "$work/job.XXXXXX")"
      mv "$work/body" "$job/body"
      mv "$work/headers" "$job/headers"
      start_group job_main "$job"
      ;;
    204) ;;
    404)
      token=""
      echo "Registration for '$name' was lost (HTTP $code); reconnecting." >&2
      register_component
      ;;
    401 | 410)
      token=""
      echo "The motherboard disconnected '$name' (HTTP $code)." >&2
      exit 1
      ;;
    *) sleep 2 ;;
  esac
done
