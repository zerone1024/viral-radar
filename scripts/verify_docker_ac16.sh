#!/bin/sh
# Production 3-Container End-to-End Isolated Verification Script (AC-16 + [P1-7] + [P0-10] + [R2-P1-03])
# Uses an ephemeral Compose project, isolated volumes, loopback-only port, random paired credentials,
# caller environment variable isolation, single-quoted literal Compose `.env` values (preventing `$`
# variable interpolation inside 60-char `$2a$14$...` bcrypt hashes), pre-flight resolved-config checks,
# and a mode-0700 private temporary directory with guaranteed EXIT/INT/TERM cleanup.
set -eu

# [R2-P1-03]: Isolate test variables from caller-exported shell environment so OS env never overrides --env-file
unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_ENV_FILES \
      SITE_ADDRESS PROXY_BIND_ADDR PROXY_HTTPS_PORT PROXY_HTTP_PORT CADDYFILE_PATH \
      BASIC_AUTH_USER BASIC_AUTH_HASH BASIC_AUTH_PASS WORKER_API_TOKEN LOG_LEVEL \
      COLLECTOR_MODE TIKHUB_API_KEY TIKHUB_BASE_URL \
      L1_MODE DEEPSEEK_API_KEY LLM_API_KEY L1_BASE_URL L1_MODEL \
      TRANSCRIPT_MODE QUSHUIYIN_API_KEY QUSHUIYIN_API_URL DASHSCOPE_API_KEY DASHSCOPE_BASE_URL \
      YTDLP_BIN WHISPER_API_KEY WHISPER_BASE_URL WHISPER_MODEL WHISPER_CLI_BIN

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/vr_ac16.XXXXXXXXXX")"
chmod 700 "$TMP_DIR"
ENV_FILE="$TMP_DIR/ac16.env"
PROJ="vr_ac16_$(python3 -c 'import secrets; print(secrets.token_hex(6))')"

resolve_compose_cmd() {
    if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
        echo "docker compose"
        return 0
    fi
    if command -v docker-compose >/dev/null 2>&1; then
        echo "docker-compose"
        return 0
    fi
    return 1
}

COMPOSE_BIN=""
if COMPOSE_BIN="$(resolve_compose_cmd)"; then
    :
else
    echo "ERROR: Neither 'docker compose' nor 'docker-compose' was found in PATH." >&2
    rm -rf "$TMP_DIR"
    exit 127
fi

cleanup() {
    rc=$?
    if [ -n "$COMPOSE_BIN" ] && [ -f "$ENV_FILE" ] && command -v docker >/dev/null 2>&1; then
        $COMPOSE_BIN -p "$PROJ" --env-file "$ENV_FILE" -f docker-compose.base.yml -f docker-compose.yml down -v --remove-orphans >/dev/null 2>&1 || true
    fi
    rm -rf "$TMP_DIR"
    exit "$rc"
}
trap cleanup EXIT INT TERM

FREE_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
RAND_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
RAND_WORKER_TOK="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
ADMIN_USER="ac16_admin"
BOOTSTRAP_HASH='$2a$14$AbCdEfGhIjKlMnOpQrStUu0123456789abcdefABCDEF012345678'

# [R2-P1-03]: Write all sensitive / `$`-bearing values using single-quoted Compose `.env` literal syntax
# (`KEY='VALUE'`) so Docker Compose dotenv never interpolates `$<alnum>` segments inside bcrypt salts.
python3 - "$ENV_FILE" "$FREE_PORT" "$ADMIN_USER" "$BOOTSTRAP_HASH" <<'PY'
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
free_port = sys.argv[2]
admin_user = sys.argv[3]
bootstrap_hash = sys.argv[4]

def sq(val: str) -> str:
    if "'" in val:
        raise ValueError("Single quote forbidden in Compose literal env token")
    return f"'{val}'"

lines = [
    "SITE_ADDRESS='localhost'",
    "PROXY_BIND_ADDR='127.0.0.1'",
    f"PROXY_HTTPS_PORT={sq(free_port)}",
    "PROXY_HTTP_PORT='18080'",
    f"BASIC_AUTH_USER={sq(admin_user)}",
    f"BASIC_AUTH_HASH={sq(bootstrap_hash)}",
    "WORKER_API_TOKEN=''",
    "COLLECTOR_MODE='mock'",
    "L1_MODE='mock'",
    "TRANSCRIPT_MODE='mock'",
]
env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
chmod 600 "$ENV_FILE"

COMPOSE_A="$COMPOSE_BIN -p $PROJ --env-file $ENV_FILE -f docker-compose.base.yml -f docker-compose.yml"

echo "[1/7] Verifying clean port isolation & literal env resolution across Mode A, Mode B, and Mode C..."
$COMPOSE_A config --environment > "$TMP_DIR/mode_a.env.resolved"
$COMPOSE_A config --format json > "$TMP_DIR/mode_a.json"
$COMPOSE_BIN -p "$PROJ" --env-file "$ENV_FILE" -f docker-compose.base.yml -f docker-compose.acme.yml config --format json > "$TMP_DIR/mode_b.json"
$COMPOSE_BIN -p "$PROJ" --env-file "$ENV_FILE" -f docker-compose.base.yml -f docker-compose.upstream-tls.yml config --format json > "$TMP_DIR/mode_c.json"

python3 - "$TMP_DIR" "$FREE_PORT" "$ADMIN_USER" "$BOOTSTRAP_HASH" "" <<'PY'
import json
import sys
from pathlib import Path

tmp_dir = Path(sys.argv[1])
free_port = str(sys.argv[2])
expected_user = sys.argv[3]
expected_hash = sys.argv[4]
expected_worker_tok = sys.argv[5]

def load_cfg(name: str) -> dict:
    return json.loads((tmp_dir / name).read_text(encoding="utf-8"))

def parse_resolved_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if len(v) >= 2 and ((v[0] == "'" and v[-1] == "'") or (v[0] == '"' and v[-1] == '"')):
            v = v[1:-1]
        out[k] = v
    return out

def unescape_compose_rendered(val: str | None) -> str:
    # [R3-P1-02]: Official Compose v2 (`compose-go`) serializes literal `$` as `$$` in `config --format json`
    # so rendered models remain re-consumable without second-pass variable interpolation.
    if val is None:
        return ""
    return str(val).replace("$$", "$")

def env_dict(svc: dict) -> dict[str, str]:
    raw = svc.get("environment") or {}
    if isinstance(raw, dict):
        return {str(k): ("" if v is None else str(v)) for k, v in raw.items()}
    out = {}
    for item in raw:
        k, _, v = str(item).partition("=")
        out[k] = v
    return out

def ports_of(data: dict, label: str) -> set[str]:
    svcs = data["services"]
    assert not svcs["backend"].get("ports"), f"backend must NOT expose host ports in {label}"
    assert not svcs["backup"].get("ports"), f"backup must NOT expose host ports in {label}"
    out = set()
    for p in (svcs["proxy"].get("ports") or []):
        if isinstance(p, dict):
            ip = p.get("host_ip") or "0.0.0.0"
            out.add(f"{ip}:{p['published']}:{p['target']}")
        else:
            out.add(str(p))
    return out

# 1) Verify raw 60-char environment resolution via `config --environment`
resolved_vars = parse_resolved_env(tmp_dir / "mode_a.env.resolved")
assert resolved_vars.get("BASIC_AUTH_USER") == expected_user, f"Env BASIC_AUTH_USER mismatch: {resolved_vars.get('BASIC_AUTH_USER')}"
assert resolved_vars.get("BASIC_AUTH_HASH") == expected_hash and len(resolved_vars["BASIC_AUTH_HASH"]) == 60, (
    f"Resolved BASIC_AUTH_HASH mismatch: len={len(resolved_vars.get('BASIC_AUTH_HASH', ''))}"
)
assert resolved_vars.get("WORKER_API_TOKEN", "") == expected_worker_tok, (
    f"Resolved WORKER_API_TOKEN unexpected override (len={len(resolved_vars.get('WORKER_API_TOKEN', ''))})"
)

# 2) Verify clean port isolation across Mode A, Mode B, and Mode C
cfg_a = load_cfg("mode_a.json")
cfg_b = load_cfg("mode_b.json")
cfg_c = load_cfg("mode_c.json")

pa = ports_of(cfg_a, "mode_a")
pb = ports_of(cfg_b, "mode_b")
pc = ports_of(cfg_c, "mode_c")
assert pa == {f"127.0.0.1:{free_port}:443"}, f"Mode A ports dirty: {pa}"
assert all(not x.endswith(f"{free_port}:443") for x in pb) and len(pb) == 2, f"Mode B ports dirty: {pb}"
assert pc == {"127.0.0.1:18080:80"}, f"Mode C ports dirty: {pc}"

# 3) Verify service environment bindings in `config --format json` (accounting for Compose `$$` escaping)
proxy_env = env_dict(cfg_a["services"]["proxy"])
backend_env = env_dict(cfg_a["services"]["backend"])
raw_proxy_hash = proxy_env.get("BASIC_AUTH_HASH", "")
unescaped_proxy_hash = unescape_compose_rendered(raw_proxy_hash)
assert unescape_compose_rendered(proxy_env.get("BASIC_AUTH_USER")) == expected_user, (
    f"BASIC_AUTH_USER mismatch: {proxy_env.get('BASIC_AUTH_USER')}"
)
assert raw_proxy_hash in (expected_hash, expected_hash.replace("$", "$$")) and unescaped_proxy_hash == expected_hash and len(unescaped_proxy_hash) == 60, (
    f"BASIC_AUTH_HASH truncated or corrupted by Compose interpolation: raw_len={len(raw_proxy_hash)}, unescaped_len={len(unescaped_proxy_hash)}"
)
assert unescape_compose_rendered(backend_env.get("WORKER_API_TOKEN")) == expected_worker_tok, (
    f"WORKER_API_TOKEN unexpected override (len={len(backend_env.get('WORKER_API_TOKEN', ''))})"
)
print("Port isolation and literal 60-char bcrypt / empty WORKER_API_TOKEN resolution verified.")
PY

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "ERROR: Docker Engine daemon is not running or accessible on this host; cannot execute live container steps [2/7]-[7/7]." >&2
    exit 127
fi

echo "[2/7] Building images, generating paired bcrypt hash, and pre-flight verifying resolved Compose config..."
$COMPOSE_A build proxy backend backup
PAIRED_HASH="$($COMPOSE_A run --rm --no-deps proxy caddy hash-password --plaintext "$RAND_PASS" | tr -d '\r\n')"
[ -n "$PAIRED_HASH" ]

python3 - "$ENV_FILE" "$PAIRED_HASH" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
h = sys.argv[2]
assert "'" not in h and h.startswith("$2") and len(h) == 60, f"Invalid paired bcrypt hash length: {len(h)}"
lines = [
    f"BASIC_AUTH_HASH='{h}'" if line.startswith("BASIC_AUTH_HASH=") else line
    for line in p.read_text(encoding="utf-8").splitlines()
]
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY

$COMPOSE_A config --environment > "$TMP_DIR/mode_a_paired_empty_tok.env"
$COMPOSE_A config --format json > "$TMP_DIR/mode_a_paired_empty_tok.json"
python3 - "$TMP_DIR/mode_a_paired_empty_tok.json" "$TMP_DIR/mode_a_paired_empty_tok.env" "$FREE_PORT" "$ADMIN_USER" "$PAIRED_HASH" "" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
env_lines = Path(sys.argv[2]).read_text(encoding="utf-8").splitlines()
free_port, expected_user, expected_hash, expected_tok = sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6]

resolved_vars = {}
for raw in env_lines:
    line = raw.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and ((v[0] == "'" and v[-1] == "'") or (v[0] == '"' and v[-1] == '"')):
            v = v[1:-1]
        resolved_vars[k.strip()] = v

def env_dict(svc: dict) -> dict[str, str]:
    raw = svc.get("environment") or {}
    if isinstance(raw, dict):
        return {str(k): ("" if v is None else str(v)) for k, v in raw.items()}
    out = {}
    for item in raw:
        k, _, v = str(item).partition("=")
        out[k] = v
    return out

def unescape_compose_rendered(val) -> str:
    return "" if val is None else str(val).replace("$$", "$")

assert resolved_vars.get("BASIC_AUTH_HASH") == expected_hash and len(resolved_vars["BASIC_AUTH_HASH"]) == 60
assert resolved_vars.get("WORKER_API_TOKEN", "") == expected_tok

proxy_env = env_dict(data["services"]["proxy"])
backend_env = env_dict(data["services"]["backend"])
ports = {f"{p.get('host_ip') or '0.0.0.0'}:{p['published']}:{p['target']}" for p in data["services"]["proxy"]["ports"]}
assert ports == {f"127.0.0.1:{free_port}:443"}, f"Unexpected Mode A ports: {ports}"
assert unescape_compose_rendered(proxy_env.get("BASIC_AUTH_USER")) == expected_user
raw_h = str(proxy_env.get("BASIC_AUTH_HASH") or "")
unesc_h = unescape_compose_rendered(raw_h)
assert raw_h in (expected_hash, expected_hash.replace("$", "$$")) and unesc_h == expected_hash and len(unesc_h) == 60, (
    f"Paired BASIC_AUTH_HASH corrupted after Compose parse: raw_len={len(raw_h)}, unescaped_len={len(unesc_h)}"
)
assert unescape_compose_rendered(backend_env.get("WORKER_API_TOKEN")) == expected_tok, "WORKER_API_TOKEN must be empty for 503 pre-check"
PY

echo "[3/7] Starting ephemeral Mode A stack on https://localhost:${FREE_PORT} (loopback only)..."
$COMPOSE_A up -d
[ "$($COMPOSE_A exec -T proxy sh -c 'printf "%s" "$BASIC_AUTH_HASH"')" = "$PAIRED_HASH" ]

CA_CERT="$TMP_DIR/caddy_root.crt"
for _ in $(seq 1 40); do
    if $COMPOSE_A cp proxy:/data/caddy/pki/authorities/local/root.crt "$CA_CERT" 2>/dev/null; then
        break
    fi
    sleep 1
done
[ -s "$CA_CERT" ]

CURL_TLS="curl -sS --cacert $CA_CERT --resolve localhost:${FREE_PORT}:127.0.0.1"
BASE_URL="https://localhost:${FREE_PORT}"

for _ in $(seq 1 30); do
    if [ "$($CURL_TLS -o /dev/null -w '%{http_code}' "${BASE_URL}/api/v1/health" 2>/dev/null || true)" = "200" ]; then
        break
    fi
    sleep 1
done

echo "[4/7] Verifying fail-closed 503 when WORKER_API_TOKEN is empty, then testing full 4-channel auth matrix..."
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/api/v1/worker/l2/claim")" = "503" ]
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/api/v1/sync/creators")" = "503" ]

python3 - "$ENV_FILE" "$RAND_WORKER_TOK" <<'PY'
import sys
from pathlib import Path

p = Path(sys.argv[1])
tok = sys.argv[2]
assert "'" not in tok and len(tok) >= 16
lines = [
    f"WORKER_API_TOKEN='{tok}'" if line.startswith("WORKER_API_TOKEN=") else line
    for line in p.read_text(encoding="utf-8").splitlines()
]
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY

$COMPOSE_A config --environment > "$TMP_DIR/mode_a_paired_active_tok.env"
$COMPOSE_A config --format json > "$TMP_DIR/mode_a_paired_active_tok.json"
python3 - "$TMP_DIR/mode_a_paired_active_tok.json" "$TMP_DIR/mode_a_paired_active_tok.env" "$PAIRED_HASH" "$RAND_WORKER_TOK" <<'PY'
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
env_lines = Path(sys.argv[2]).read_text(encoding="utf-8").splitlines()
expected_hash, expected_tok = sys.argv[3], sys.argv[4]

resolved_vars = {}
for raw in env_lines:
    line = raw.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and ((v[0] == "'" and v[-1] == "'") or (v[0] == '"' and v[-1] == '"')):
            v = v[1:-1]
        resolved_vars[k.strip()] = v

def env_dict(svc: dict) -> dict[str, str]:
    raw = svc.get("environment") or {}
    if isinstance(raw, dict):
        return {str(k): ("" if v is None else str(v)) for k, v in raw.items()}
    out = {}
    for item in raw:
        k, _, v = str(item).partition("=")
        out[k] = v
    return out

def unescape_compose_rendered(val) -> str:
    return "" if val is None else str(val).replace("$$", "$")

assert resolved_vars.get("BASIC_AUTH_HASH") == expected_hash and len(resolved_vars["BASIC_AUTH_HASH"]) == 60
assert resolved_vars.get("WORKER_API_TOKEN") == expected_tok

proxy_env = env_dict(data["services"]["proxy"])
backend_env = env_dict(data["services"]["backend"])
raw_h = str(proxy_env.get("BASIC_AUTH_HASH") or "")
assert raw_h in (expected_hash, expected_hash.replace("$", "$$")) and unescape_compose_rendered(raw_h) == expected_hash
assert unescape_compose_rendered(backend_env.get("WORKER_API_TOKEN")) == expected_tok
PY

$COMPOSE_A up -d backend

for _ in $(seq 1 30); do
    if [ "$($CURL_TLS -H "Authorization: Bearer ${RAND_WORKER_TOK}" -H "Content-Type: application/json" -d '{"worker_id":"ac16","limit":1}' -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/api/v1/worker/l2/claim" 2>/dev/null || true)" = "200" ]; then
        break
    fi
    sleep 1
done

# Channel 1: Public health endpoint
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' "${BASE_URL}/api/v1/health")" = "200" ]
# Channel 2 & 3: Management & browser import endpoints protected by paired Basic Auth
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' "${BASE_URL}/api/v1/dashboard")" = "401" ]
[ "$($CURL_TLS -u "${ADMIN_USER}:wrong_password" -o /dev/null -w '%{http_code}' "${BASE_URL}/api/v1/dashboard")" = "401" ]
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/api/v1/creators/import")" = "401" ]
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/api/v1/works/import")" = "401" ]
[ "$($CURL_TLS -u "${ADMIN_USER}:${RAND_PASS}" -o /dev/null -w '%{http_code}' "${BASE_URL}/api/v1/dashboard")" = "200" ]
# Channel 4: Machine endpoints exempt from Basic Auth, strictly requiring constant-time Bearer token
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/api/v1/worker/l2/claim")" = "401" ]
[ "$($CURL_TLS -H "Authorization: Bearer wrong_token" -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/api/v1/worker/l2/claim")" = "401" ]
[ "$($CURL_TLS -H "Authorization: Bearer ${RAND_WORKER_TOK}" -H "Content-Type: application/json" -d '{"worker_id":"ac16","limit":1}' -o /dev/null -w '%{http_code}' -X POST "${BASE_URL}/api/v1/worker/l2/claim")" = "200" ]

echo "[5/7] Importing known work, caching real non-placeholder WebP cover, and verifying SQLite backup integrity..."
$CURL_TLS -u "${ADMIN_USER}:${RAND_PASS}" -H "Content-Type: application/json" \
  -d '{"is_demo":false,"creators":[{"platform":"xhs","platform_id":"u_ac16","name":"AC16User","followers":20000,"posts":[{"id":"w_ac16","title":"AC16 Known Work","create_time":1733600000,"likes":4500,"content_type":"图文","cover_url":"https://sns-webpic-qc.xhscdn.com/ac16/real_cover.png","work_url":"https://www.xiaohongshu.com/explore/w_ac16"}]}]}' \
  -X POST "${BASE_URL}/api/v1/works/import" > "$TMP_DIR/import_resp.json"

WORK_ID="$($CURL_TLS -u "${ADMIN_USER}:${RAND_PASS}" "${BASE_URL}/api/v1/works?q=AC16" | python3 -c 'import json,sys; items=json.load(sys.stdin)["items"]; assert len(items)==1; print(items[0]["id"])')"
PLACEHOLDER_HASH="$($CURL_TLS -u "${ADMIN_USER}:${RAND_PASS}" "${BASE_URL}/api/v1/media/covers/999999" | shasum -a 256 | awk '{print $1}')"

# Materialize a genuine non-placeholder WebP cover in /data/covers for WORK_ID (simulating completed upstream cache before upstream goes offline)
$COMPOSE_A exec -T backend uv run --no-sync python - "$WORK_ID" <<'PY'
import io, sqlite3, sys
from pathlib import Path
from PIL import Image
from app.core.safe_media import cover_cache_filename, transcode_image_bytes_to_webp

wid = int(sys.argv[1])
conn = sqlite3.connect("/data/viral_radar.db")
row = conn.execute("SELECT created_at, cover_url FROM works WHERE id = ?", (wid,)).fetchone()
conn.close()
assert row is not None
img = Image.new("RGB", (240, 320), color=(198, 40, 40))
buf = io.BytesIO()
img.save(buf, format="PNG")
webp = transcode_image_bytes_to_webp(buf.getvalue())
fname = cover_cache_filename(wid, row[0], row[1])
out = Path("/data/covers") / fname
out.parent.mkdir(parents=True, exist_ok=True)
out.write_bytes(webp)
PY

COVER_HASH_BEFORE="$($CURL_TLS -u "${ADMIN_USER}:${RAND_PASS}" "${BASE_URL}/api/v1/media/covers/${WORK_ID}" | shasum -a 256 | awk '{print $1}')"
[ -n "$COVER_HASH_BEFORE" ]
[ "$COVER_HASH_BEFORE" != "$PLACEHOLDER_HASH" ]

$COMPOSE_A exec -T backup sh -c '
  mkdir -p /data/backups
  touch /data/backups/viral_radar_20200101_000000.db
  touch -t 202001010000.00 /data/backups/viral_radar_20200101_000000.db
  OUT_FILE="$(/usr/local/bin/backup.sh)"
  [ -f "$OUT_FILE" ]
  [ ! -f /data/backups/viral_radar_20200101_000000.db ]
  [ "$(sqlite3 -init /dev/null -batch -noheader -list "$OUT_FILE" "PRAGMA integrity_check;")" = "ok" ]
  [ "$(sqlite3 -init /dev/null -batch -noheader -list "$OUT_FILE" "SELECT COUNT(*) FROM works WHERE platform_work_id='\''w_ac16'\'';")" = "1" ]
'

echo "[6/7] Destroying & recreating backend container and verifying known work + cached cover SHA-256..."
$COMPOSE_A rm -sf backend
$COMPOSE_A up -d backend

for _ in $(seq 1 30); do
    if [ "$($CURL_TLS -o /dev/null -w '%{http_code}' "${BASE_URL}/api/v1/health" 2>/dev/null || true)" = "200" ]; then
        break
    fi
    sleep 1
done

FOUND="$($CURL_TLS -u "${ADMIN_USER}:${RAND_PASS}" "${BASE_URL}/api/v1/works/${WORK_ID}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["work"]["platform_work_id"])')"
[ "$FOUND" = "w_ac16" ]

COVER_HASH_AFTER="$($CURL_TLS -u "${ADMIN_USER}:${RAND_PASS}" "${BASE_URL}/api/v1/media/covers/${WORK_ID}" | shasum -a 256 | awk '{print $1}')"
[ "$COVER_HASH_AFTER" = "$COVER_HASH_BEFORE" ]
[ "$COVER_HASH_AFTER" != "$PLACEHOLDER_HASH" ]

echo "[7/7] AC-16 isolated Docker Compose verification PASSED (cleaning up ephemeral project $PROJ)."
