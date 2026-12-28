#!/usr/bin/env bash
set -Eeuo pipefail

usage() {
  printf 'Usage: %s <image> [platform]\n' "${0##*/}" >&2
  printf 'Example: %s mail-sender:release linux/amd64\n' "${0##*/}" >&2
}

if [[ $# -lt 1 || $# -gt 2 ]]; then
  usage
  exit 2
fi

image=$1
platform=${2:-}
if [[ -z "$image" ]]; then
  usage
  exit 2
fi

command -v docker >/dev/null 2>&1 || { printf 'docker is required\n' >&2; exit 1; }
docker image inspect "$image" >/dev/null

fixture=$(mktemp -d "${TMPDIR:-/tmp}/mail-sender-smoke.XXXXXX")
container="mail-sender-smoke-$$-${RANDOM}"
cleanup() {
  docker rm -f "$container" >/dev/null 2>&1 || true
  rm -rf "$fixture"
}
trap cleanup EXIT INT TERM

mkdir -p "$fixture/secrets"
chmod 755 "$fixture" "$fixture/secrets"
printf 'synthetic-smoke-password\n' >"$fixture/secrets/imap-password"
printf 'synthetic-smoke-token-0123456789-abcdef\n' >"$fixture/secrets/direct-token"
chmod 644 "$fixture/secrets/imap-password" "$fixture/secrets/direct-token"

cat >"$fixture/settings.yaml" <<'YAML'
version: 1
default_identity: smoke
identities:
  smoke:
    name: Synthetic Smoke Sender
    email: smoke@example.invalid
imap:
  host: imap.example.invalid
  port: 993
  username: smoke@example.invalid
  password_file: /run/secrets/imap-password
  timeout: 1
  folders:
    drafts: Drafts
access:
  direct_token_file: /run/secrets/direct-token
  tunnel_token_file: null
YAML
chmod 644 "$fixture/settings.yaml"

run_args=(run --detach --name "$container" --network none --read-only
  --tmpfs /tmp:rw,noexec,nosuid,size=64m
  --tmpfs /data:rw,noexec,nosuid,size=64m,uid=10001,gid=10001,mode=700
  --env MAIL_SENDER_CONSOLE=on
  --mount "type=bind,src=$fixture/settings.yaml,dst=/config/settings.yaml,readonly"
  --mount "type=bind,src=$fixture/secrets/imap-password,dst=/run/secrets/imap-password,readonly"
  --mount "type=bind,src=$fixture/secrets/direct-token,dst=/run/secrets/direct-token,readonly")
if [[ -n "$platform" ]]; then
  run_args+=(--platform "$platform")
fi
run_args+=("$image")
docker "${run_args[@]}" >/dev/null

printf 'Waiting for draft-mode readiness'
ready=0
for _ in {1..30}; do
  if docker exec "$container" python -c 'import json,urllib.request; r=urllib.request.urlopen("http://127.0.0.1:8000/healthz",timeout=2); d=json.load(r); assert d == {"status":"ready","mode":"drafts"}' >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
printf '\n'
if [[ $ready -ne 1 ]]; then
  docker logs "$container" >&2 || true
  printf 'Container did not become ready in draft mode\n' >&2
  exit 1
fi

docker exec -i "$container" python - <<'PY'
import json
import urllib.error
import urllib.request

base = "http://127.0.0.1:8000"
try:
    urllib.request.urlopen(base + "/mcp", timeout=3)
except urllib.error.HTTPError as error:
    if error.code != 401:
        raise SystemExit(f"Unauthenticated MCP request returned HTTP {error.code}, expected 401")
else:
    raise SystemExit("Unauthenticated MCP request unexpectedly succeeded")

request = urllib.request.Request(
    base + "/mcp",
    data=json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "container-smoke", "version": "1"},
        },
    }).encode(),
    headers={
        "Authorization": "Bearer synthetic-smoke-token-0123456789-abcdef",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Host": "127.0.0.1:8000",
    },
    method="POST",
)
with urllib.request.urlopen(request, timeout=5) as response:
    body = response.read().decode()
    if response.status != 200:
        raise SystemExit(f"Authenticated MCP initialize returned HTTP {response.status}")
    payload = json.loads(body)
    if payload.get("result", {}).get("serverInfo", {}).get("name") != "Mail Sender MCP":
        raise SystemExit("Authenticated MCP initialize returned an unexpected response")
PY

docker exec -i "$container" python - <<'PY'
import ssl
import urllib.request

# The console uses its own self-signed certificate.
context = ssl._create_unverified_context()
for path, expected in (("/", b"Einrichtungscode"), ("/console.css", b"--accent")):
    with urllib.request.urlopen("https://127.0.0.1:8443" + path, context=context, timeout=5) as response:
        if response.status != 200 or expected not in response.read():
            raise SystemExit(f"Unexpected console response for {path}")
PY
docker logs "$container" 2>&1 | grep 'console setup code: ' >/dev/null || { printf 'Setup code missing in the log\n' >&2; exit 1; }

printf 'Container smoke check passed (%s)\n' "$image"
