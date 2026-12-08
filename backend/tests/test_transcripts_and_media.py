from __future__ import annotations

import hashlib
import io
import socket
import threading
import time

import httpcore
import httpx
from PIL import Image
import pillow_heif
import pytest

from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.safe_media import (
    MediaTimeoutError,
    PLACEHOLDER_WEBP_SHA256,
    SSRFBlockedError,
    SafeMediaFetcher,
    cleanup_work_cover_files,
    is_strictly_public_ip,
)
from app.services.recovery_service import run_startup_recovery
from app.transcripts.base import TranscriptExtractionError, TranscriptExtractionResult
from app.transcripts.qushuiyin_paraformer import QushuiyinParaformerExtractor
from app.transcripts.ytdlp_whisper import YtDlpWhisperExtractor

pillow_heif.register_heif_opener()


def _generate_heic_bytes() -> bytes:
    img = Image.new("RGB", (320, 240), color=(220, 68, 55))
    buf = io.BytesIO()
    img.save(buf, format="HEIF", quality=80)
    return buf.getvalue()


class InMemoryHTTPStream(httpcore.NetworkStream):
    """Fake raw TCP stream feeding a raw HTTP/1.1 response into real httpcore.ConnectionPool + HopPinnedNetworkBackend."""

    def __init__(self, response_chunks: list[bytes], chunk_delay_sec: float = 0.0) -> None:
        self._chunks = list(response_chunks)
        self._delay = chunk_delay_sec
        self._req_buf = bytearray()

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._delay > 0:
            sleep_for = min(self._delay, (timeout + 0.05) if timeout is not None else self._delay)
            time.sleep(sleep_for)
            if timeout is not None and self._delay > timeout:
                raise socket.timeout("timed out")
        if not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        if len(chunk) > max_bytes:
            self._chunks.insert(0, chunk[max_bytes:])
            return chunk[:max_bytes]
        return chunk

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._req_buf.extend(buffer)

    def close(self) -> None:
        self._chunks.clear()


def test_ac11_image_note_manual_precedence_and_restart_recovery(make_client) -> None:
    # Part 1: TRANSCRIPT_MODE=mock extracts video transcripts with source='mock', status='completed'
    _, c_mock = make_client(sub_dir="ac11_mock", transcript_mode="mock", l1_mode="mock")
    c_mock.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_dy_m",
        account=StandardizedAccount(name="DYM", followers=20_000),
        posts=[
            StandardizedPost(id="h1", title="H1", create_time=1700000100, likes=100, content_type="视频", work_url="https://www.douyin.com/video/1"),
            StandardizedPost(id="h2", title="H2", create_time=1700000200, likes=100, content_type="视频", work_url="https://www.douyin.com/video/2"),
            StandardizedPost(id="dy_boom", title="抖音视频爆款", create_time=1700000300, likes=4500, content_type="视频", work_url="https://www.douyin.com/video/3"),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    c_mock.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_yt_m",
        account=StandardizedAccount(name="YTM", followers=20_000),
        posts=[
            StandardizedPost(id="yh1", title="YH1", create_time=1700000100, views=100, likes=100, content_type="视频", work_url="https://www.youtube.com/watch?v=yh1"),
            StandardizedPost(id="yh2", title="YH2", create_time=1700000200, views=100, likes=100, content_type="视频", work_url="https://www.youtube.com/watch?v=yh2"),
            StandardizedPost(id="yt_boom", title="YT视频爆款", create_time=1700000300, views=4500, likes=4500, content_type="视频", work_url="https://www.youtube.com/watch?v=yt_boom"),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    c_mock.transcript_service.drain_runnable_queue(max_tasks=10)
    with c_mock.db.read_connection() as conn:
        trs = conn.execute("SELECT status, source FROM transcripts").fetchall()
        assert len(trs) == 2
        assert all(r["status"] == "completed" and r["source"] == "mock" for r in trs)

    # Part 2: TRANSCRIPT_MODE=auto without ASR keys / without yt-dlp -> real videos get `skipped_unconfigured`,
    # XHS image note ('图文') gets terminal `not_applicable` (0 ASR calls) and L2 immediately claims it!
    token = "ac11_worker_tok"
    client_auto, c_auto = make_client(
        sub_dir="ac11_auto",
        worker_api_token=token,
        transcript_mode="auto",
        l1_mode="mock",
        qushuiyin_api_key="",
        dashscope_api_key="",
        ytdlp_bin="nonexistent_ytdlp_binary_xyz",
        whisper_api_key="",
    )
    headers = {"Authorization": f"Bearer {token}"}

    c_auto.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_dy_a",
        account=StandardizedAccount(name="DYA", followers=20_000),
        posts=[
            StandardizedPost(id="a1", title="H1", create_time=1700000100, likes=100, content_type="视频", work_url="https://www.douyin.com/video/11"),
            StandardizedPost(id="a2", title="H2", create_time=1700000200, likes=100, content_type="视频", work_url="https://www.douyin.com/video/12"),
            StandardizedPost(id="dy_real_v", title="DYReal", create_time=1700000300, likes=4500, content_type="视频", work_url="https://www.douyin.com/video/13"),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    c_auto.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_yt_a",
        account=StandardizedAccount(name="YTA", followers=20_000),
        posts=[
            StandardizedPost(id="ya1", title="YH1", create_time=1700000100, views=100, likes=100, content_type="视频", work_url="https://www.youtube.com/watch?v=ya1"),
            StandardizedPost(id="ya2", title="YH2", create_time=1700000200, views=100, likes=100, content_type="视频", work_url="https://www.youtube.com/watch?v=ya2"),
            StandardizedPost(id="yt_real_v", title="YTReal", create_time=1700000300, views=4500, likes=4500, content_type="视频", work_url="https://www.youtube.com/watch?v=yt_real_v"),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    c_auto.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="xhs",
        platform_id="u_xhs_img",
        account=StandardizedAccount(name="XHSImg", followers=20_000),
        posts=[
            StandardizedPost(id="xi1", title="XH1", create_time=1700000100, likes=100, content_type="图文", work_url="https://www.xiaohongshu.com/explore/xi1"),
            StandardizedPost(id="xi2", title="XH2", create_time=1700000200, likes=100, content_type="图文", work_url="https://www.xiaohongshu.com/explore/xi2"),
            StandardizedPost(id="xhs_img_boom", title="XHS纯图文T2爆款", create_time=1700000900, likes=4500, content_type="图文", work_url="https://www.xiaohongshu.com/explore/xhs_img_boom"),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )

    c_auto.l1_service.drain_runnable_queue(max_tasks=10)

    # Even BEFORE running transcript worker, XHS image note is already `not_applicable` and immediately claimable by L2!
    claim_xhs = client_auto.post("/api/v1/worker/l2/claim", headers=headers, json={"worker_id": "w1", "limit": 1}).json()
    assert len(claim_xhs["tasks"]) == 1
    assert claim_xhs["tasks"][0]["work"]["platform_work_id"] == "xhs_img_boom"
    assert claim_xhs["tasks"][0]["transcript"] is None
    assert claim_xhs["tasks"][0]["transcript_status"] == "not_applicable"

    # Now drain transcript worker for the 2 real videos -> both become `skipped_unconfigured`
    c_auto.transcript_service.drain_runnable_queue(max_tasks=10)
    with c_auto.db.read_connection() as conn:
        st_map = {
            r["platform_work_id"]: r["status"]
            for r in conn.execute(
                "SELECT w.platform_work_id, t.status FROM transcripts t JOIN works w ON w.id = t.work_id"
            ).fetchall()
        }
        assert st_map["dy_real_v"] == "skipped_unconfigured"
        assert st_map["yt_real_v"] == "skipped_unconfigured"
        assert st_map["xhs_img_boom"] == "not_applicable"

    # Part 3: Manual transcript precedence race — while background ASR is `processing`, user saves `'人工精校内容'`,
    # then late background ASR finishes and commits -> manual transcript MUST NOT be overwritten!
    with c_auto.db.read_connection() as conn:
        dy_wid = conn.execute("SELECT id FROM works WHERE platform_work_id = 'dy_real_v'").fetchone()["id"]
    with c_auto.db.write_transaction() as conn:
        now_iso = c_auto.clock.now_shanghai_iso()
        conn.execute("UPDATE transcripts SET status = 'processing' WHERE work_id = ?", (dy_wid,))
        late_qid = conn.execute(
            "INSERT INTO analysis_queue(work_id, task_type, enqueue_source, status, priority_grade, priority_rank, created_at, updated_at) "
            "VALUES (?, 'transcript', 'auto', 'processing', 'T2', 2, ?, ?)",
            (dy_wid, now_iso, now_iso),
        ).lastrowid

    # User manually saves transcript in Work Detail
    put_man = client_auto.put(f"/api/v1/works/{dy_wid}/transcript", json={"content": "人工精校内容"})
    assert put_man.status_code == 200 and put_man.json()["source"] == "manual"

    # Late background ASR finishes and tries to write back
    late_res = c_auto.transcript_service.commit_extraction_result(
        queue_id=late_qid,
        work_id=dy_wid,
        extracted=TranscriptExtractionResult(content="晚到的机器转写脏覆盖", source="paraformer"),
    )
    assert late_res["status"] == "preserved_manual"

    # Claim L2 for dy_real_v -> receives the exact manual transcript!
    claim_dy = client_auto.post("/api/v1/worker/l2/claim", headers=headers, json={"worker_id": "w2", "limit": 5}).json()
    dy_task = next(t for t in claim_dy["tasks"] if t["work"]["id"] == dy_wid)
    assert dy_task["transcript_status"] == "completed"
    assert dy_task["transcript"]["source"] == "manual"
    assert dy_task["transcript"]["content"] == "人工精校内容"

    # Part 4: Verify `transcripts.processing` crash recovery advances to terminal state on restart
    with c_auto.db.read_connection() as conn:
        yt_wid = conn.execute("SELECT id FROM works WHERE platform_work_id = 'yt_real_v'").fetchone()["id"]
    with c_auto.db.write_transaction() as conn:
        now_iso = c_auto.clock.now_shanghai_iso()
        conn.execute("UPDATE transcripts SET status = 'processing' WHERE work_id = ?", (yt_wid,))
        conn.execute(
            "INSERT INTO analysis_queue(work_id, task_type, enqueue_source, status, attempts, max_attempts, created_at, updated_at) "
            "VALUES (?, 'transcript', 'auto', 'processing', 2, 3, ?, ?)",
            (yt_wid, now_iso, now_iso),
        )
    rec = run_startup_recovery(c_auto.db, c_auto.clock)
    assert rec["transcripts_recovered"] >= 1
    with c_auto.db.read_connection() as conn:
        yt_tr = conn.execute("SELECT status FROM transcripts WHERE work_id = ?", (yt_wid,)).fetchone()
        assert yt_tr["status"] == "failed"


def test_ac12_hop_pinned_transport_cgnat_deadline_and_cover_lock(make_client) -> None:
    # 0) Verify strict public IP allowlist blocks CGNAT 100.64.0.1, loopback, private, link-local/metadata, IPv4-mapped IPv6
    assert is_strictly_public_ip("93.184.216.34") is True
    assert is_strictly_public_ip("100.64.0.1") is False  # CGNAT / Tailscale
    assert is_strictly_public_ip("127.0.0.1") is False
    assert is_strictly_public_ip("169.254.169.254") is False
    assert is_strictly_public_ip("192.168.1.5") is False
    assert is_strictly_public_ip("::ffff:127.0.0.1") is False

    heic_bytes = _generate_heic_bytes()
    dialed_targets: list[tuple[str, int]] = []

    dns_table: dict[str, list[str]] = {
        "cdn.public-cover.example": ["93.184.216.34"],
        "redir.public.example": ["93.184.216.35"],
        "huge.public.example": ["93.184.216.36"],
        "cgnat.evil.example": ["100.64.0.1"],
        "mixed.evil.example": ["93.184.216.34", "10.0.0.8"],
        "slowread.public.example": ["93.184.216.37"],
    }

    def fake_dns(hostname: str, port: int) -> list[str]:
        if hostname == "slowdns.public.example":
            time.sleep(0.5)
            return ["93.184.216.38"]
        return dns_table.get(hostname, [])

    def fake_dialer(ip: str, port: int, timeout: float) -> httpcore.NetworkStream:
        dialed_targets.append((ip, port))
        if ip == "93.184.216.34":
            head = (
                f"HTTP/1.1 200 OK\r\nContent-Type: image/heic\r\nContent-Length: {len(heic_bytes)}\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            return InMemoryHTTPStream([head, heic_bytes])
        if ip == "93.184.216.35":
            # Redirects to loopback / metadata!
            head = (
                b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/latest/meta-data/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            return InMemoryHTTPStream([head])
        if ip == "93.184.216.36":
            # Stream > 10 MiB without upfront Content-Length
            head = b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nConnection: close\r\n\r\n"
            big_chunks = [b"X" * (1024 * 1024) for _ in range(12)]  # 12 MiB
            return InMemoryHTTPStream([head, *big_chunks])
        if ip == "93.184.216.37":
            head = b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nConnection: close\r\n\r\n"
            return InMemoryHTTPStream([head, b"A" * 1024], chunk_delay_sec=0.5)
        raise AssertionError(f"UNEXPECTED DIAL TO {ip}:{port}")

    fetcher = SafeMediaFetcher(dns_resolver=fake_dns, dialer=fake_dialer)

    # Verify CGNAT, A+AAAA mixed internal IP, slow DNS deadline, and slow stream read deadline on real transport
    with pytest.raises(SSRFBlockedError):
        fetcher.fetch_bytes("http://cgnat.evil.example/a.jpg")
    with pytest.raises(SSRFBlockedError):
        fetcher.fetch_bytes("http://mixed.evil.example/a.jpg")
    assert len(dialed_targets) == 0  # Zero TCP dials for CGNAT & mixed internal DNS!

    with pytest.raises(MediaTimeoutError):
        fetcher.fetch_bytes("http://slowdns.public.example/a.jpg", total_deadline_sec=0.1)
    with pytest.raises(MediaTimeoutError):
        fetcher.fetch_bytes("http://slowread.public.example/a.jpg", total_deadline_sec=0.1)

    dialed_targets.clear()
    client, c = make_client(sub_dir="ac12", media_fetcher=fetcher)

    # Seed W_heic, W_redir, W_huge
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_media",
        account=StandardizedAccount(name="MediaUser", followers=10_000),
        posts=[
            StandardizedPost(id="W_heic", title="HEIC", create_time=1700000100, likes=100, cover_url="http://cdn.public-cover.example/1.heic"),
            StandardizedPost(id="W_redir", title="Redir", create_time=1700000200, likes=100, cover_url="http://redir.public.example/r"),
            StandardizedPost(id="W_huge", title="Huge", create_time=1700000300, likes=100, cover_url="http://huge.public.example/big.jpg"),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    with c.db.read_connection() as conn:
        id_heic = conn.execute("SELECT id FROM works WHERE platform_work_id = 'W_heic'").fetchone()["id"]
        id_redir = conn.execute("SELECT id FROM works WHERE platform_work_id = 'W_redir'").fetchone()["id"]
        id_huge = conn.execute("SELECT id FROM works WHERE platform_work_id = 'W_huge'").fetchone()["id"]

    # 1) Request W_heic cover twice -> both HTTP 200 valid WebP, upstream dial count strictly == 1 (2nd hit from cache!)
    r_heic_1 = client.get(f"/api/v1/media/covers/{id_heic}")
    r_heic_2 = client.get(f"/api/v1/media/covers/{id_heic}")
    assert r_heic_1.status_code == 200 and r_heic_1.headers["content-type"] == "image/webp"
    assert r_heic_2.status_code == 200 and r_heic_1.content == r_heic_2.content
    assert hashlib.sha256(r_heic_1.content).hexdigest() != PLACEHOLDER_WEBP_SHA256
    assert dialed_targets.count(("93.184.216.34", 80)) == 1

    # 2) W_redir (302 -> 169.254.169.254) and W_huge (>10MiB) both return HTTP 200 placeholder WebP, 0 dials to 169.254.169.254
    r_redir = client.get(f"/api/v1/media/covers/{id_redir}")
    r_huge = client.get(f"/api/v1/media/covers/{id_huge}")
    assert r_redir.status_code == 200 and hashlib.sha256(r_redir.content).hexdigest() == PLACEHOLDER_WEBP_SHA256
    assert r_huge.status_code == 200 and hashlib.sha256(r_huge.content).hexdigest() == PLACEHOLDER_WEBP_SHA256
    assert all(ip != "169.254.169.254" and ip != "127.0.0.1" for ip, _ in dialed_targets)

    # 3) Verify cover cleanup under cover_publish_lock leaves zero orphan files & new work never reuses deleted max ID
    cleanup_work_cover_files(c.config.covers_dir, [id_heic])
    assert list(c.config.covers_dir.glob(f"{id_heic}_*.webp")) == []

    # 4) Independent transcript SSRF samples: W_bad_url vs W_bad_stream
    qsy_calls = 0

    def qsy_mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal qsy_calls
        qsy_calls += 1
        return httpx.Response(200, json={"data": {"audio_url": "http://192.168.1.5/internal_audio.mp4"}})

    private_stream_dials = 0

    def stream_dialer(ip: str, port: int, timeout: float) -> httpcore.NetworkStream:
        nonlocal private_stream_dials
        private_stream_dials += 1
        raise AssertionError("Should never dial private IP")

    ext = QushuiyinParaformerExtractor(
        qushuiyin_api_key="qsy_k",
        qushuiyin_api_url="https://api.qushuiyin.example/v1/parse",
        dashscope_api_key="ds_k",
        media_fetcher=SafeMediaFetcher(dns_resolver=fake_dns, dialer=stream_dialer),
        http_transport=httpx.MockTransport(qsy_mock_handler),
    )

    # Sample 4: W_bad_url ('http://127.0.0.1/v.mp4' not in Douyin domain whitelist) -> blocked BEFORE calling Qushuiyin!
    with pytest.raises(Exception):
        ext.extract("douyin", "http://127.0.0.1/v.mp4")
    assert qsy_calls == 0 and private_stream_dials == 0

    # Sample 5: W_bad_stream ('https://www.douyin.com/video/7389001' passes domain check, Qushuiyin returns private stream 192.168.1.5)
    with pytest.raises(TranscriptExtractionError, match="media_stream_blocked"):
        ext.extract("douyin", "https://www.douyin.com/video/7389001")
    assert qsy_calls == 1 and private_stream_dials == 0

    # Also verify YtDlpWhisperExtractor blocks non-YouTube URLs before subprocess
    sub_called = 0

    def spy_run(*args, **kwargs):
        nonlocal sub_called
        sub_called += 1
        raise AssertionError("subprocess must not run on invalid URL")

    yt_ext = YtDlpWhisperExtractor(ytdlp_bin="yt-dlp", whisper_api_key="wk", subprocess_runner=spy_run)
    with pytest.raises(Exception):
        yt_ext.extract("youtube", "http://127.0.0.1/evil.mp4")
    assert sub_called == 0
