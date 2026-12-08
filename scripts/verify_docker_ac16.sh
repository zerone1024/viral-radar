#!/bin/sh
# Production 3-Container End-to-End Isolated Verification Script (AC-16 + [P1-7] + [P0-10])
# Uses an ephemeral Compose project, isolated volumes, loopback-only port, random paired credentials,
# and a mode-0700 private temporary directory with guaranteed EXIT/INT/TERM cleanup so any existing
# deployment and credentials remain 100% untouched.
set -eu

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/vr_ac16.XXXXXXXXXX")"
chmod 700 "$TMP_DIR"
ENV_FILE="$TMP_DIR/ac16.env"
PROJ="vr_ac16_$(python3 -c 'import secrets; print(secrets.token_hex(6))')"

cleanup() {
    rc=$?
    if command -v docker >/dev/null 2>&1 && [ -f "$ENV_FILE" ]; then
        docker compose -p "$PROJ" --env-file "$ENV_FILE" -f docker-compose.base.yml -f docker-compose.yml down -v --remove-orphans >/dev/null 2>&1 || true
    fi
    rm -rf "$TMP_DIR"
    exit "$rc"
}
trap cleanup EXIT INT TERM

FREE_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1]); s.close()')"
RAND_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
RAND_WORKER_TOK="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
ADMIN_USER="ac16_admin"

# Bootstrap minimal env file (empty WORKER_API_TOKEN initially to test fail-closed 503)
cat >"$ENV_FILE" <<EOF
SITE_ADDRESS=localhost
PROXY_BIND_ADDR=127.0.0.1
PROXY_HTTPS_PORT=${FREE_PORT}
PROXY_HTTP_PORT=18080
BASIC_AUTH_USER=${ADMIN_USER}
BASIC_AUTH_HASH=\$2a\$14\$000000000000000000000u0000000000000000000000000000000
WORKER_API_TOKEN=
COLLECTOR_MODE=mock
L1_MODE=mock
TRANSCRIPT_MODE=mock
EOF
chmod 600 "$ENV_FILE"

COMPOSE_A="docker compose -p $PROJ --env-file $ENV_FILE -f docker-compose.base.yml -f docker-compose.yml"

echo "[1/7] Verifying clean port isolation across Mode A, Mode B, and Mode C..."
$COMPOSE_A config > "$TMP_DIR/mode_a.yml"
docker compose -p "$PROJ" --env-file "$ENV_FILE" -f docker-compose.base.yml -f docker-compose.acme.yml config > "$TMP_DIR/mode_b.yml"
docker compose -p "$PROJ" --env-file "$ENV_FILE" -f docker-compose.base.yml -f docker-compose.upstream-tls.yml config > "$TMP_DIR/mode_c.yml"

python3 - "$TMP_DIR" "$FREE_PORT" <<'PY'
import sys, yaml
from pathlib import Path

tmp_dir = Path(sys.argv[1])
free_port = str(sys.argv[2])

def ports_of(path: Path) -> set[str]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    svcs = data["services"]
    assert not svcs["backend"].get("ports"), f"backend must NOT expose host ports in {path}"
    assert not svcs["backup"].get("ports"), f"backup must NOT expose host ports in {path}"
    out = set()
    for p in (svcs["proxy"].get("ports") or []):
        if isinstance(p, dict):
            ip = p.get("host_ip") or "0.0.0.0"
            out.add(f"{ip}:{p['published']}:{p['target']}")
        else:
            out.add(str(p))
    return out

pa = ports_of(tmp_dir / "mode_a.yml")
pb = ports_of(tmp_dir / "mode_b.yml")
pc = ports_of(tmp_dir / "mode_c.yml")
assert pa == {f"127.0.0.1:{free_port}:443"}, f"Mode A ports dirty: {pa}"
assert all(not x.endswith(f"{free_port}:443") for x in pb) and len(pb) == 2, f"Mode B ports dirty: {pb}"
assert pc == {"127.0.0.1:18080:80"}, f"Mode C ports dirty: {pc}"
print("Port isolation verified (loopback Mode A / clean Mode B / loopback Mode C).")
PY

echo "[2/7] Building images and generating paired bcrypt hash for random Basic Auth secret..."
$COMPOSE_A build proxy backend backup
PAIRED_HASH="$($COMPOSE_A run --rm --no-deps proxy caddy hash-password --plaintext "$RAND_PASS" | tr -d '\r\n')"
[ -n "$PAIRED_HASH" ]

python3 - "$ENV_FILE" "$PAIRED_HASH" <<'PY'
import sys
from pathlib import Path
p = Path(sys.argv[1])
h = sys.argv[2]
lines = [
    f"BASIC_AUTH_HASH={h}" if line.startswith("BASIC_AUTH_HASH=") else line
    for line in p.read_text(encoding="utf-8").splitlines()
]
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY

echo "[3/7] Starting ephemeral Mode A stack on https://localhost:${FREE_PORT} (loopback only)..."
$COMPOSE_A up -d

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
lines = [
    f"WORKER_API_TOKEN={tok}" if line.startswith("WORKER_API_TOKEN=") else line
    for line in p.read_text(encoding="utf-8").splitlines()
]
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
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
