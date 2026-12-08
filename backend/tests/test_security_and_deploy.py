from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from typing import Any

import httpcore
import httpx
from PIL import Image
import yaml

from app.analyzers.l1_openai import OpenAICompatibleL1Client
from app.collectors.base import StandardizedAccount, StandardizedPost
from app.collectors.tikhub import TikHubCollector
from app.core.safe_media import PLACEHOLDER_WEBP_SHA256, SafeMediaFetcher
from app.schemas.api import L1SettingsConfig, SettingsUpdatePayload
from tests.conftest import REPO_ROOT


_ENV_INTERP_RE = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _interpolate_compose_str(s: str, env: dict[str, str] | None = None) -> str:
    e = env or {}

    def repl(m: re.Match[str]) -> str:
        var = m.group(1)
        default = m.group(2) or ""
        return e.get(var, default)

    return _ENV_INTERP_RE.sub(repl, s)


def _merge_compose_files(paths: list[Path], env: dict[str, str] | None = None) -> dict[str, Any]:
    """Faithful Docker Compose multi-file service merger (ports merged by target+published+ip unique tuple, volumes by target)."""
    merged: dict[str, Any] = {"services": {}, "volumes": {}, "networks": {}}
    for p in paths:
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        for top_key in ("volumes", "networks"):
            if isinstance(doc.get(top_key), dict):
                merged[top_key].update(doc[top_key])
        for svc_name, svc_def in (doc.get("services") or {}).items():
            if svc_name not in merged["services"]:
                merged["services"][svc_name] = dict(svc_def)
                continue
            dst = merged["services"][svc_name]
            for k, v in svc_def.items():
                if k == "ports":
                    # Docker Compose merges `ports` lists instead of replacing them!
                    existing_ports = list(dst.get("ports") or [])
                    for item in v or []:
                        if item not in existing_ports:
                            existing_ports.append(item)
                    dst["ports"] = existing_ports
                elif k == "volumes":
                    by_target: dict[str, str] = {}
                    for vol in list(dst.get("volumes") or []) + list(v or []):
                        parts = str(vol).split(":")
                        target = parts[1] if len(parts) >= 2 else str(vol)
                        by_target[target] = str(vol)
                    dst["volumes"] = list(by_target.values())
                elif isinstance(v, dict) and isinstance(dst.get(k), dict):
                    dst[k] = {**dst[k], **v}
                else:
                    dst[k] = v

    # Interpolate ports strings
    for svc in merged["services"].values():
        if "ports" in svc:
            svc["ports"] = [_interpolate_compose_str(str(x), env) for x in svc["ports"]]
    return merged


def test_ac15_zero_sentinel_leak_with_build_time_sentinels(make_client, tmp_path: Path) -> None:
    sentinels = {
        "TIKHUB_API_KEY": "SENTINEL_TK_901",
        "DEEPSEEK_API_KEY": "SENTINEL_DS_902",
        "WORKER_API_TOKEN": "SENTINEL_WK_903",
        "LLM_API_KEY": "SENTINEL_LLM_904",
        "L2_LLM_API_KEY": "SENTINEL_L2_905",
        "BASIC_AUTH_PASS": "SENTINEL_BP_906",
    }

    log_capture = io.StringIO()
    stream_handler = logging.StreamHandler(log_capture)
    logging.getLogger().addHandler(stream_handler)

    try:
        client, c = make_client(
            sub_dir="ac15",
            collector_mode="live",
            l1_mode="live",
            tikhub_api_key=sentinels["TIKHUB_API_KEY"],
            deepseek_api_key=sentinels["DEEPSEEK_API_KEY"],
            worker_api_token=sentinels["WORKER_API_TOKEN"],
            llm_api_key=sentinels["LLM_API_KEY"],
            l2_llm_api_key=sentinels["L2_LLM_API_KEY"],
            basic_auth_pass=sentinels["BASIC_AUTH_PASS"],
        )

        # 1) Query all management APIs + trigger a 422 validation error echoing a sentinel value
        c.demo_seed_service.load_demo_data()
        api_blobs: list[str] = [
            client.get("/api/v1/settings").text,
            client.get("/api/v1/dashboard").text,
            client.get("/api/v1/creators").text,
            client.get("/api/v1/works").text,
            client.get("/api/v1/sop").text,
            client.get("/api/v1/scans").text,
            client.post("/api/v1/creators", json={"platform": "invalid_plat", "platform_id": sentinels["TIKHUB_API_KEY"]}).text,
        ]

        # 2) Trigger upstream 401 failures echoing the secret in upstream response body for both TikHub & L1
        c.settings_service.update_settings(
            SettingsUpdatePayload(
                l1=L1SettingsConfig(
                    daily_budget_usd="0.50",
                    daily_max_count=100,
                    pricing_mode="fixed",
                    fixed_call_cost_usd="0.05",
                    confirm_active_pricing=True,
                )
            )
        )
        client.post("/api/v1/creators", json={"platform": "douyin", "platform_id": "u_401", "name": "U401", "followers": 20000})

        def leak_401_handler(req: httpx.Request) -> httpx.Response:
            auth = req.headers.get("authorization", "")
            return httpx.Response(401, json={"error": f"Invalid key received: {auth} / {sentinels['DEEPSEEK_API_KEY']}"})

        c.scan_service._collector_factory = lambda drv: TikHubCollector(
            api_key=sentinels["TIKHUB_API_KEY"],
            transport=httpx.MockTransport(leak_401_handler),
        )
        c.scan_service.enqueue_scan("all", "manual")
        c.scan_service.process_one_pending_scan()

        c.ingestion_service.ingest_creator_batch(
            is_demo=0,
            platform="douyin",
            platform_id="u_401",
            account=StandardizedAccount(name="U401", followers=20_000),
            posts=[
                StandardizedPost(id="h1", title="H1", create_time=1700000100, likes=100),
                StandardizedPost(id="h2", title="H2", create_time=1700000200, likes=100),
                StandardizedPost(id="b1", title="Boom", create_time=1700000300, likes=5000),
            ],
            batch_observed_at="2026-12-09T12:00:00+08:00",
        )
        c.l1_service._live_client_factory = lambda snap: OpenAICompatibleL1Client(
            api_key=sentinels["DEEPSEEK_API_KEY"],
            transport=httpx.MockTransport(leak_401_handler),
        )
        c.l1_service.drain_runnable_queue(max_tasks=5)

        api_blobs.append(client.get("/api/v1/scans").text)
        with c.db.read_connection() as conn:
            db_dump = "\n".join(
                str(dict(r))
                for tbl in ("scan_log", "analysis_queue", "app_settings")
                for r in conn.execute(f"SELECT * FROM {tbl}").fetchall()
            )

        # Also run l2_worker.py against an invalid endpoint with sentinel token & verify zero sentinel leak
        worker_proc = subprocess.run(
            [
                "python3",
                str(REPO_ROOT / "scripts" / "l2_worker.py"),
                "--api-base",
                "http://127.0.0.1:1",
                "--mode",
                "mock",
            ],
            env={**os.environ, **sentinels},
            capture_output=True,
            text=True,
            check=False,
        )

        # 3) If frontend package.json & node_modules are installed, execute `npm run build` WITH sentinels injected and scan dist/!
        frontend_dir = REPO_ROOT / "frontend"
        dist_text_blobs: list[str] = []
        if (frontend_dir / "package.json").is_file() and (frontend_dir / "node_modules").is_dir():
            out_dir = tmp_path / "sentinel_dist"
            build_proc = subprocess.run(
                ["npm", "run", "build", "--", "--outDir", str(out_dir)],
                cwd=str(frontend_dir),
                env={**os.environ, **sentinels},
                capture_output=True,
                text=True,
                check=True,
            )
            assert out_dir.is_dir()
            files_scanned = 0
            for fp in out_dir.rglob("*"):
                if fp.is_file():
                    files_scanned += 1
                    dist_text_blobs.append(fp.read_bytes().decode("utf-8", errors="ignore"))
            assert files_scanned >= 2

        combined_haystack = "\n".join(
            [
                *api_blobs,
                log_capture.getvalue(),
                db_dump,
                worker_proc.stdout,
                worker_proc.stderr,
                *dist_text_blobs,
            ]
        )
        for key_name, sentinel_val in sentinels.items():
            assert sentinel_val not in combined_haystack, f"Leaked {key_name} sentinel!"
    finally:
        logging.getLogger().removeHandler(stream_handler)


def test_ac16_and_gate2_p1_7_three_compose_modes_port_isolation_backup_and_cover_persistence(
    make_client, tmp_path: Path
) -> None:
    # --- 1) [P1-7] Verify 3 Docker Compose modes have strictly isolated ports and zero host ports on backend ---
    base_yml = REPO_ROOT / "docker-compose.base.yml"
    mode_a_yml = REPO_ROOT / "docker-compose.yml"
    mode_b_yml = REPO_ROOT / "docker-compose.acme.yml"
    mode_c_yml = REPO_ROOT / "docker-compose.upstream-tls.yml"

    for f in (base_yml, mode_a_yml, mode_b_yml, mode_c_yml):
        assert f.is_file(), f"Missing compose file: {f}"

    base_doc = _merge_compose_files([base_yml])
    assert not base_doc["services"]["proxy"].get("ports")
    assert not base_doc["services"]["backend"].get("ports")
    assert base_doc["services"]["backend"].get("expose") == ["8000"]

    mode_a_merged = _merge_compose_files([base_yml, mode_a_yml])
    mode_a_standalone = _merge_compose_files([mode_a_yml])
    mode_b_merged = _merge_compose_files([base_yml, mode_b_yml])
    mode_c_merged = _merge_compose_files([base_yml, mode_c_yml])

    assert mode_a_merged["services"]["proxy"]["ports"] == ["0.0.0.0:8443:443"]
    assert mode_a_standalone["services"]["proxy"]["ports"] == ["0.0.0.0:8443:443"]
    assert mode_b_merged["services"]["proxy"]["ports"] == ["80:80", "443:443"]
    assert mode_c_merged["services"]["proxy"]["ports"] == ["127.0.0.1:8080:80"]

    for name, doc in (
        ("mode_a", mode_a_merged),
        ("mode_b", mode_b_merged),
        ("mode_c", mode_c_merged),
    ):
        assert not doc["services"]["backend"].get("ports"), f"{name} backend must not publish host ports"
        assert doc["services"]["backend"].get("expose") == ["8000"]
        assert not doc["services"]["backup"].get("ports")

    # Verify Caddyfiles exist and match their TLS / HTTP roles
    caddy_a = (REPO_ROOT / "Caddyfile").read_text(encoding="utf-8")
    caddy_b = (REPO_ROOT / "deploy" / "Caddyfile.acme").read_text(encoding="utf-8")
    caddy_c = (REPO_ROOT / "deploy" / "Caddyfile.upstream").read_text(encoding="utf-8")
    assert "tls internal" in caddy_a and "/api/v1/worker/*" in caddy_a and "basic_auth" in caddy_a
    assert "tls internal" not in caddy_b and "/api/v1/sync/*" in caddy_b
    assert caddy_c.strip().startswith("http://:80") and "tls internal" not in caddy_c

    # --- 2) Four-channel auth matrix verification (Basic Auth enabled + Bearer Token 200 / 401 / 503) ---
    client_auth, _ = make_client(
        sub_dir="ac16_auth",
        backend_basic_auth_enabled=True,
        basic_auth_user="admin",
        basic_auth_pass="s3cr3t_pass",
        worker_api_token="valid_machine_tok",
    )
    basic_hdr = {"Authorization": "Basic " + base64.b64encode(b"admin:s3cr3t_pass").decode("ascii")}

    # Health probe is public
    assert client_auth.get("/api/v1/health").status_code == 200
    assert client_auth.get("/api/v1/health").json() == {"status": "ok"}

    # Management endpoints & browser import require Basic Auth (no Bearer needed)
    assert client_auth.get("/api/v1/dashboard").status_code == 401
    assert client_auth.post("/api/v1/creators/import", json={"items": []}).status_code == 401
    assert client_auth.get("/api/v1/dashboard", headers=basic_hdr).status_code == 200
    assert (
        client_auth.post(
            "/api/v1/creators/import",
            headers=basic_hdr,
            json={"items": [{"platform": "douyin", "platform_id": "u1", "name": "U1"}]},
        ).status_code
        == 200
    )

    # Machine /worker/* and /sync/* exempt from Basic Auth, require Bearer Token
    assert client_auth.post("/api/v1/worker/l2/claim", json={}).status_code == 401
    assert client_auth.post("/api/v1/sync/creators", headers=basic_hdr, json={"items": []}).status_code == 401
    assert (
        client_auth.post(
            "/api/v1/worker/l2/claim",
            headers={"Authorization": "Bearer valid_machine_tok"},
            json={"worker_id": "w1", "limit": 1},
        ).status_code
        == 200
    )
    assert (
        client_auth.post(
            "/api/v1/sync/creators",
            headers={"Authorization": "Bearer valid_machine_tok"},
            json={"items": [{"platform": "xhs", "platform_id": "u_sync", "name": "SyncU", "followers": 1000}]},
        ).status_code
        == 200
    )

    # Unconfigured WORKER_API_TOKEN -> 503 Service Unavailable
    client_503, _ = make_client(sub_dir="ac16_503", worker_api_token="")
    assert client_503.post("/api/v1/worker/l2/claim", headers={"Authorization": "Bearer anything"}).status_code == 503
    assert client_503.post("/api/v1/sync/works", headers={"Authorization": "Bearer anything"}).status_code == 503

    # --- 3) Real `/bin/sh scripts/backup.sh` sentinel write + read-back + 14d+1h vs 13d+23h retention + cover persistence ---
    img_buf = io.BytesIO()
    Image.new("RGB", (200, 200), color=(30, 144, 255)).save(img_buf, format="PNG")
    png_bytes = img_buf.getvalue()
    upstream_alive = True

    class StreamStub(httpcore.NetworkStream):
        def __init__(self, data: bytes) -> None:
            self._buf = data

        def read(self, max_bytes: int, timeout=None) -> bytes:
            if not self._buf:
                return b""
            out, self._buf = self._buf[:max_bytes], self._buf[max_bytes:]
            return out

        def write(self, buffer: bytes, timeout=None) -> None:
            pass

        def close(self) -> None:
            self._buf = b""

    def toggle_dialer(ip: str, port: int, timeout: float) -> httpcore.NetworkStream:
        if not upstream_alive:
            raise ConnectionRefusedError("upstream_shut_down")
        raw = (
            f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: {len(png_bytes)}\r\nConnection: close\r\n\r\n"
        ).encode("ascii") + png_bytes
        return StreamStub(raw)

    fetcher = SafeMediaFetcher(
        dns_resolver=lambda host, port: ["93.184.216.34"],
        dialer=toggle_dialer,
    )

    persist_subdir = "ac16_persist"
    client_p1, c_p1 = make_client(sub_dir=persist_subdir, media_fetcher=fetcher)
    imp = client_p1.post(
        "/api/v1/works/import",
        json={
            "is_demo": False,
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "u_persist",
                    "name": "PersistCreator",
                    "followers": 20000,
                    "posts": [
                        {
                            "id": "w_known_persist",
                            "title": "Known Persist Work",
                            "create_time": 1733600000,
                            "likes": 4500,
                            "cover_url": "http://cdn.example.com/cover.png",
                            "work_url": "https://www.douyin.com/video/73999",
                        }
                    ],
                }
            ],
        },
    )
    assert imp.status_code == 200
    wid = client_p1.get("/api/v1/works").json()["items"][0]["id"]

    # Fetch real cover WebP and record SHA-256 != placeholder
    cov1 = client_p1.get(f"/api/v1/media/covers/{wid}")
    assert cov1.status_code == 200
    sha_before = hashlib.sha256(cov1.content).hexdigest()
    assert sha_before != PLACEHOLDER_WEBP_SHA256

    # Run `/bin/sh scripts/backup.sh` with pre-planted 14d+1h old backup (deleted) and 13d+23h backup (retained)
    backup_dir = tmp_path / "ac16_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    old_14d_1h = backup_dir / "viral_radar_20200101_000000.db"
    keep_13d_23h = backup_dir / "viral_radar_20261125_000000.db"
    old_14d_1h.write_bytes(b"old")
    keep_13d_23h.write_bytes(b"keep")

    now_ep = time.time()
    os.utime(old_14d_1h, (now_ep - (14 * 86400 + 3600), now_ep - (14 * 86400 + 3600)))
    os.utime(keep_13d_23h, (now_ep - (13 * 86400 + 23 * 3600), now_ep - (13 * 86400 + 23 * 3600)))

    subprocess.run(
        ["/bin/sh", str(REPO_ROOT / "scripts" / "backup.sh")],
        env={
            **os.environ,
            "DB_PATH": str(c_p1.config.db_path),
            "BACKUP_DIR": str(backup_dir),
            "RETENTION_DAYS": "14",
        },
        check=True,
    )

    assert not old_14d_1h.exists(), "14d+1h old backup must be deleted"
    assert keep_13d_23h.exists(), "13d+23h backup must be retained"
    new_backups = [p for p in backup_dir.glob("viral_radar_*.db") if p != keep_13d_23h]
    assert len(new_backups) == 1

    with sqlite3.connect(str(new_backups[0])) as bconn:
        assert bconn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert bconn.execute("SELECT COUNT(*) FROM works WHERE platform_work_id = 'w_known_persist'").fetchone()[0] == 1
        guard_val = bconn.execute(
            "SELECT json_extract(value_json, '$.restored_unreconciled') FROM app_settings WHERE key = 'backup_restore_guard'"
        ).fetchone()[0]
        assert int(guard_val) == 1

    # Shut down upstream image server and recreate backend instance on the same DATA_DIR!
    upstream_alive = False
    c_p1.shutdown()

    client_p2, _ = make_client(sub_dir=persist_subdir, media_fetcher=fetcher)
    w_reloaded = client_p2.get(f"/api/v1/works/{wid}")
    assert w_reloaded.status_code == 200
    assert w_reloaded.json()["work"]["platform_work_id"] == "w_known_persist"

    cov2 = client_p2.get(f"/api/v1/media/covers/{wid}")
    assert cov2.status_code == 200
    assert hashlib.sha256(cov2.content).hexdigest() == sha_before
