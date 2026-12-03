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

unplug() {
  if [ -n "$token" ]; then
    curl -sS -o /dev/null -X DELETE -H "Authorization: Bearer $token" "$hub/components/$name" || true
    echo "Unplugged $name from the motherboard."
  fi
  rm -rf "$work"
}
trap unplug EXIT
trap 'exit 130' INT TERM

token="$(curl -fsS -X POST \
  -H "Authorization: Bearer $api_key" \
  -H "X-Component-Name: $name" \
  -H "X-Component-Root: $root" \
  -H "X-Component-Allow: $allow" \
  "$hub/components")"
echo "Plugged $root into the motherboard as '$name' (allows: $allow). Press Ctrl-C to unplug."

header() {
  grep -i "^$1:" "$work/headers" | head -n 1 | cut -d' ' -f2- | tr -d '\r' || true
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
    --data-binary "@$work/output" \
    "$hub/components/$name/jobs/$1" || true
}

allowed() {
  case ",$allow," in *",$1,"*) return 0 ;; *) return 1 ;; esac
}

run_job() {
  local id kind path timeout status
  id="$(header X-Job-Id)"
  kind="$(header X-Job-Kind)"
  path="$(resolve "$(header X-Job-Path)")"
  timeout="$(header X-Job-Timeout)"
  : > "$work/output"
  if ! allowed "$kind" && ! { [[ "$kind" == "list" ]] && allowed "read"; }; then
    echo "$kind is not allowed by this component" > "$work/output"
    report "$id" 126
    return
  fi
  status=0
  case "$kind" in
    exec)
      if command -v timeout >/dev/null 2>&1; then
        (cd "$root" && timeout "$timeout" bash "$work/body" < /dev/null) > "$work/output" 2>&1 || status=$?
      else
        (cd "$root" && bash "$work/body" < /dev/null) > "$work/output" 2>&1 || status=$?
      fi
      ;;
    read)
      path="$(resolve_workspace_path "$(header X-Job-Path)")" || { echo "Path escapes the connected workspace" > "$work/output"; report "$id" 126; return; }
      cat -- "$path" > "$work/output" 2> "$work/error" || { status=$?; mv "$work/error" "$work/output"; }
      ;;
    list)
      path="$(resolve_workspace_path "$(header X-Job-Path)")" || { echo "Path escapes the connected workspace" > "$work/output"; report "$id" 126; return; }
      find "$path" -maxdepth 2 -type f -print 2> "$work/error" | head -200 > "$work/output" || { status=$?; mv "$work/error" "$work/output"; }
      ;;
    write)
      { mkdir -p -- "$(dirname -- "$path")" && cp -- "$work/body" "$path"; } > "$work/output" 2>&1 || status=$?
      ;;
    *)
      echo "Unknown job kind: $kind" > "$work/output"
      status=127
      ;;
  esac
  echo "$(date '+%H:%M:%S') $kind -> $status"
  report "$id" "$status"
}

while true; do
  code="$(curl -sS -o "$work/body" -D "$work/headers" -w '%{http_code}' \
    -H "Authorization: Bearer $token" \
    "$hub/components/$name/jobs/next" 2>/dev/null || echo 000)"
  case "$code" in
    200) run_job ;;
    204) ;;
    401 | 404 | 410) token=""; echo "The motherboard disconnected $name." >&2; exit 1 ;;
    *) sleep 2 ;;
  esac
done
