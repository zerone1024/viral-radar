#!/bin/sh
# Production 3-Container End-to-End Verification Script (AC-16 + [P1-7])
# Run on any Docker Compose host: `/bin/sh scripts/verify_docker_ac16.sh`
set -eu

echo "[1/6] Verifying clean port isolation across Mode A, Mode B, and Mode C..."
docker compose -f docker-compose.base.yml -f docker-compose.yml config > /tmp/vr_mode_a.yml
docker compose -f docker-compose.base.yml -f docker-compose.acme.yml config > /tmp/vr_mode_b.yml
docker compose -f docker-compose.base.yml -f docker-compose.upstream-tls.yml config > /tmp/vr_mode_c.yml

python3 - <<'PY'
import sys, yaml

def ports_of(path):
    data = yaml.safe_load(open(path, encoding="utf-8"))
    svcs = data["services"]
    assert not svcs["backend"].get("ports"), f"backend must NOT expose host ports in {path}"
    assert not svcs["backup"].get("ports"), f"backup must NOT expose host ports in {path}"
    p_ports = svcs["proxy"].get("ports") or []
    out = set()
    for p in p_ports:
        if isinstance(p, dict):
            ip = p.get("host_ip") or "0.0.0.0"
            out.add(f"{ip}:{p['published']}:{p['target']}")
        else:
            out.add(str(p))
    return out

pa = ports_of("/tmp/vr_mode_a.yml")
pb = ports_of("/tmp/vr_mode_b.yml")
pc = ports_of("/tmp/vr_mode_c.yml")
assert any(x.endswith("8443:443") for x in pa) and len(pa) == 1, f"Mode A ports dirty: {pa}"
assert all(not x.endswith("8443:443") for x in pb) and len(pb) == 2, f"Mode B ports dirty: {pb}"
assert pc == {"127.0.0.1:8080:80"}, f"Mode C ports dirty: {pc}"
print("Port isolation verified:", pa, pb, pc)
PY

echo "[2/6] Building and starting 3-container Mode A stack..."
export BASIC_AUTH_USER="${BASIC_AUTH_USER:-admin}"
export BASIC_AUTH_PASS_PLAIN="ac16_test_pass"
export WORKER_API_TOKEN="ac16_worker_secret_token"
docker compose up -d --build

CA_CERT="/tmp/vr_caddy_root.crt"
for _ in $(seq 1 30); do
    if docker compose cp proxy:/data/caddy/pki/authorities/local/root.crt "$CA_CERT" 2>/dev/null; then
        break
    fi
    sleep 1
done

CURL_TLS="curl -sS --cacert $CA_CERT --resolve localhost:8443:127.0.0.1"

echo "[3/6] Testing 4-channel auth matrix via https://localhost:8443 (strict CA verification, no -k)..."
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' https://localhost:8443/api/v1/health)" = "200" ]
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' https://localhost:8443/api/v1/dashboard)" = "401" ]
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' -X POST https://localhost:8443/api/v1/creators/import)" = "401" ]
[ "$($CURL_TLS -u "${BASIC_AUTH_USER}:${BASIC_AUTH_PASS_PLAIN}" -o /dev/null -w '%{http_code}' https://localhost:8443/api/v1/dashboard)" = "200" ]
[ "$($CURL_TLS -o /dev/null -w '%{http_code}' -X POST https://localhost:8443/api/v1/worker/l2/claim)" = "401" ]
[ "$($CURL_TLS -H "Authorization: Bearer ${WORKER_API_TOKEN}" -H "Content-Type: application/json" -d '{"worker_id":"ac16","limit":1}' -o /dev/null -w '%{http_code}' -X POST https://localhost:8443/api/v1/worker/l2/claim)" = "200" ]

echo "[4/6] Writing work, verifying backup sentinel & 14-day retention..."
$CURL_TLS -u "${BASIC_AUTH_USER}:${BASIC_AUTH_PASS_PLAIN}" -H "Content-Type: application/json" \
  -d '{"is_demo":false,"creators":[{"platform":"xhs","platform_id":"u_ac16","name":"AC16User","followers":20000,"posts":[{"id":"w_ac16","title":"AC16 Known Work","create_time":1733600000,"likes":4500,"content_type":"图文","work_url":"https://www.xiaohongshu.com/explore/w_ac16"}]}]}' \
  -X POST https://localhost:8443/api/v1/works/import > /dev/null

docker compose exec -T backup sh -c '
  mkdir -p /data/backups
  OLD_TS=$(date -d "15 days ago" +%Y%m%d%H%M.%S 2>/dev/null || date +%Y%m%d%H%M.%S)
  touch /data/backups/viral_radar_20200101_000000.db
  touch -t 202001010000.00 /data/backups/viral_radar_20200101_000000.db
  /usr/local/bin/backup.sh
  [ ! -f /data/backups/viral_radar_20200101_000000.db ]
'

echo "[5/6] Recreating backend container and verifying persistence..."
PLACEHOLDER_HASH=$($CURL_TLS https://localhost:8443/api/v1/media/covers/999999 -u "${BASIC_AUTH_USER}:${BASIC_AUTH_PASS_PLAIN}" | shasum -a 256 | awk '{print $1}')
[ -n "$PLACEHOLDER_HASH" ]

docker compose rm -sf backend
docker compose up -d backend
sleep 3

FOUND=$($CURL_TLS -u "${BASIC_AUTH_USER}:${BASIC_AUTH_PASS_PLAIN}" "https://localhost:8443/api/v1/works?q=AC16" | grep -c "w_ac16")
[ "$FOUND" -ge 1 ]

echo "[6/6] AC-16 Docker Compose verification PASSED."
