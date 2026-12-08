from __future__ import annotations

import json
from pathlib import Path
import subprocess

import httpx
import pytest

from app.analyzers.l1_openai import L1UpstreamError, OpenAICompatibleL1Client
from app.collectors.base import FetchResult, StandardizedAccount, StandardizedPost
from app.collectors.tikhub import TikHubCollector, TikHubCollectorError
from app.core.safe_media import SafeMediaFetcher
from app.transcripts.base import TranscriptExtractionError
from app.transcripts.qushuiyin_paraformer import QushuiyinParaformerExtractor
from app.transcripts.ytdlp_whisper import YtDlpWhisperExtractor
import httpcore


class SimpleBytesStream(httpcore.NetworkStream):
    def __init__(self, body: bytes) -> None:
        raw = (
            f"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        ).encode("ascii") + body
        self._buf = raw

    def read(self, max_bytes: int, timeout=None) -> bytes:
        out, self._buf = self._buf[:max_bytes], self._buf[max_bytes:]
        return out

    def write(self, buffer: bytes, timeout=None) -> None:
        pass

    def close(self) -> None:
        self._buf = b""

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        return self


def test_ac17_official_tikhub_youtube_routes_and_same_id_isolation(make_client) -> None:
    # --- Part 1: Drive all 4 real external adapters on both SUCCESS and FAILURE paths with fixed upstream fixtures ---
    requested_paths: list[str] = []

    def tikhub_handler(req: httpx.Request) -> httpx.Response:
        requested_paths.append(f"{req.url.path}?{req.url.query.decode('ascii')}")
        p = req.url.path
        if p == "/api/v1/douyin/app/v3/fetch_user_post_videos":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "has_more": 0,
                        "max_cursor": 0,
                        "aweme_list": [
                            {
                                "aweme_id": "7388001",
                                "desc": "抖音真实报文作品",
                                "create_time": 1733600100,
                                "author": {"nickname": "抖音真号", "follower_count": 35000},
                                "statistics": {"digg_count": 4800, "comment_count": 210, "collect_count": 900, "share_count": 320},
                                "video": {"cover": {"url_list": ["https://p3.douyinpic.com/cover1.heic"]}},
                            }
                        ],
                    },
                },
            )
        if p == "/api/v1/xiaohongshu/app_v2/get_user_info":
            return httpx.Response(200, json={"code": 200, "data": {"data": {"nickname": "小红书真号", "fans": "2.4万"}}})
        if p == "/api/v1/xiaohongshu/app_v2/get_user_posted_notes":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "data": {
                            "has_more": False,
                            "notes": [
                                {
                                    "id": "66b8001",
                                    "display_title": "小红书真实图文",
                                    "time": 1733600200,
                                    "likes": 1800,
                                    "collected_count": 2200,
                                    "comments_count": 95,
                                    "type": "normal",
                                    "images_list": [{"url": "https://sns-img.xhscdn.com/1.jpg"}],
                                }
                            ],
                        }
                    },
                },
            )
        # Official TikHub V5.3.2 YouTube Web V2 routes ([P0-5])
        if p == "/api/v1/youtube/web_v2/get_channel_description":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "title": "Real YouTube Tech",
                        "subscriber_count": "98.4K subscribers",
                        "avatar": [{"url": "https://yt3.ggpht.com/av.jpg"}],
                    },
                },
            )
        if p == "/api/v1/youtube/web_v2/get_channel_videos":
            q = req.url.params
            if "continuation_token" not in q:
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "data": {
                            "channel": {"title": "Real YouTube Tech", "subscriber_count": "98.4K subscribers"},
                            "continuation_token": "CONT_PAGE_2",
                            "has_more": True,
                            "videos": [
                                {
                                    "video_id": "yt_vid_p1",
                                    "title": "Page 1 Video",
                                    "view_count": "343,369 views",
                                    "published_time": "18 hours ago",
                                    "thumbnails": [{"url": "https://i.ytimg.com/vi/yt_vid_p1/hqdefault.jpg"}],
                                }
                            ],
                        },
                    },
                )
            else:
                # Continuation page intentionally omits top-level `channel` object per official TikHub spec!
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "data": {
                            "has_more": False,
                            "videos": [
                                {
                                    "video_id": "yt_vid_p2",
                                    "title": "Page 2 Video Relative Fallback",
                                    "view_count": "12.5K views",
                                    "published_time": "3 days ago",
                                }
                            ],
                        },
                    },
                )
        if p == "/api/v1/youtube/web_v2/get_video_info":
            vid = req.url.params.get("video_id")
            if vid == "yt_vid_p1":
                return httpx.Response(
                    200,
                    json={
                        "code": 200,
                        "data": {
                            "playerResponse": {
                                "videoDetails": {"title": "Page 1 Video", "viewCount": "343369"},
                                "microformat": {"playerMicroformatRenderer": {"publishDate": "2026-12-07"}},
                            },
                            "initialData": {
                                "contents": {"like this video along with 15,400 other people": True}
                            },
                        },
                    },
                )
            return httpx.Response(200, json={"code": 200, "data": {"like_count_text": "1.2K"}})
        return httpx.Response(404)

    th_collector = TikHubCollector(api_key="tk_live", transport=httpx.MockTransport(tikhub_handler))
    dy_res = th_collector.fetch_creator_posts("douyin", "MS4wLjABAAAA_real")
    xhs_res = th_collector.fetch_creator_posts("xhs", "xhs_real_u1")
    yt_res = th_collector.fetch_creator_posts("youtube", "UC_real_chan")

    assert dy_res.account.followers == 35000 and dy_res.posts[0].likes == 4800 and dy_res.posts[0].views is None
    assert xhs_res.account.followers == 24000 and xhs_res.posts[0].collects == 2200 and xhs_res.posts[0].content_type == "图文"
    assert yt_res.account.followers == 98400
    assert len(yt_res.posts) == 2
    assert yt_res.posts[0].views == 343369 and yt_res.posts[0].likes == 15400 and yt_res.posts[0].create_time > 1700000000
    assert yt_res.posts[1].views == 12500 and yt_res.posts[1].likes == 1200
    assert any("/api/v1/youtube/web_v2/get_channel_description" in u for u in requested_paths)
    assert any("/api/v1/youtube/web_v2/get_channel_videos" in u and "continuation_token=CONT_PAGE_2" in u for u in requested_paths)
    assert any("/api/v1/youtube/web_v2/get_video_info" in u for u in requested_paths)

    # TikHub failure path -> raises TikHubCollectorError, never returns Mock
    th_fail = TikHubCollector(api_key="tk_bad", transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"code": 401})))
    with pytest.raises(TikHubCollectorError):
        th_fail.fetch_creator_posts("douyin", "MS4wLjABAAAA_real")

    # Adapter 2: OpenAICompatibleL1Client success & failure
    l1_ok = OpenAICompatibleL1Client(
        api_key="sk_ok",
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={
                    "model": "deepseek-flash",
                    "choices": [{"message": {"content": '{"summary":"S","factors":["F"],"confidence":0.8,"caveats":[],"life":"长青","life_reason":"R"}'}}],
                    "usage": {"prompt_tokens": 310, "completion_tokens": 75, "total_tokens": 385},
                },
            )
        ),
    )
    l1_resp = l1_ok.complete([{"role": "user", "content": "hi"}], model="deepseek-flash")
    assert l1_resp.source == "live" and l1_resp.prompt_tokens == 310 and l1_resp.completion_tokens == 75

    l1_bad = OpenAICompatibleL1Client(api_key="sk_bad", transport=httpx.MockTransport(lambda r: httpx.Response(403, text="Forbidden")))
    with pytest.raises(L1UpstreamError):
        l1_bad.complete([{"role": "user", "content": "hi"}], model="deepseek-flash")

    # Adapter 3: QushuiyinParaformerExtractor success & failure
    def qsy_ds_ok_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "qushuiyin" in u:
            return httpx.Response(200, json={"data": {"audio_url": "https://cdn.public-audio.example/v.mp4"}})
        if "/uploads" in u:
            return httpx.Response(
                200,
                json={"data": {"upload_host": "https://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com/upload", "upload_dir": "asr_tmp", "oss_access_key_id": "k", "signature": "s", "policy": "p"}},
            )
        if "res.json" in u:
            return httpx.Response(
                200,
                json={"properties": {"original_duration_in_milliseconds": 45000}, "transcripts": [{"text": "百炼真实转写文本"}]},
            )
        if "oss-cn-beijing.aliyuncs.com" in u:
            return httpx.Response(200)
        if "/services/audio/asr/transcription" in u:
            assert req.headers.get("X-DashScope-OssResourceResolve") == "enable"
            return httpx.Response(200, json={"output": {"task_id": "task_123"}})
        if "/tasks/task_123" in u:
            return httpx.Response(
                200,
                json={"output": {"task_status": "SUCCEEDED", "results": [{"transcription_url": "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/res.json"}]}},
            )
        return httpx.Response(404)

    para_ok = QushuiyinParaformerExtractor(
        qushuiyin_api_key="qk",
        qushuiyin_api_url="https://api.qushuiyin.example/v1/parse",
        dashscope_api_key="dk",
        media_fetcher=SafeMediaFetcher(
            dns_resolver=lambda h, p: ["93.184.216.34"],
            dialer=lambda ip, p, t: SimpleBytesStream(b"FAKE_MP4_AUDIO_BYTES"),
        ),
        http_transport=httpx.MockTransport(qsy_ds_ok_handler),
        sleep_fn=lambda s: None,
    )
    tr_para = para_ok.extract("douyin", "https://www.douyin.com/video/7388001")
    assert tr_para.source == "paraformer" and tr_para.content == "百炼真实转写文本" and tr_para.duration_sec == 45.0

    para_fail = QushuiyinParaformerExtractor(
        qushuiyin_api_key="qk",
        qushuiyin_api_url="https://api.qushuiyin.example/v1/parse",
        dashscope_api_key="dk",
        http_transport=httpx.MockTransport(lambda r: httpx.Response(500)),
    )
    with pytest.raises(TranscriptExtractionError):
        para_fail.extract("douyin", "https://www.douyin.com/video/7388001")

    # Adapter 4: YtDlpWhisperExtractor success & failure (verifying shell=False!)
    def fake_ytdlp_runner(cmd, **kwargs):
        assert kwargs.get("shell") is False
        assert "--" in cmd
        out_idx = cmd.index("-o") + 1
        out_dir = Path(cmd[out_idx]).parent
        (out_dir / "audio.m4a").write_bytes(b"FAKE_M4A")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    yt_ok = YtDlpWhisperExtractor(
        ytdlp_bin="yt-dlp",
        whisper_api_key="wk_ok",
        subprocess_runner=fake_ytdlp_runner,
        http_transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"text": "Whisper 真实转写字幕", "language": "en", "duration": 120.5})
        ),
    )
    tr_yt = yt_ok.extract("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert tr_yt.source == "whisper" and tr_yt.content == "Whisper 真实转写字幕"

    yt_fail = YtDlpWhisperExtractor(
        ytdlp_bin="yt-dlp",
        whisper_api_key="wk_bad",
        subprocess_runner=fake_ytdlp_runner,
        http_transport=httpx.MockTransport(lambda r: httpx.Response(401)),
    )
    with pytest.raises(TranscriptExtractionError):
        yt_fail.extract("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    # --- Part 2: Same `(douyin, u_same, w_same)` ID in Demo vs Real domains — bidirectional import & clear consistency ---
    demo_payload = {
        "is_demo": True,
        "observed_at": "2026-12-09T10:00:00+08:00",
        "creators": [
            {
                "platform": "douyin",
                "platform_id": "u_same",
                "name": "DemoHuge",
                "followers": 999999,
                "posts": [
                    {"id": "dh1", "title": "DH1", "create_time": 1700000100, "likes": 999999},
                    {"id": "dh2", "title": "DH2", "create_time": 1700000200, "likes": 999999},
                    {"id": "w_same", "title": "DemoSame", "create_time": 1700000300, "likes": 888888},
                ],
            }
        ],
    }
    real_payload = {
        "is_demo": False,
        "observed_at": "2026-12-09T11:00:00+08:00",
        "creators": [
            {
                "platform": "douyin",
                "platform_id": "u_same",
                "name": "RealCreator",
                "followers": 20000,
                "posts": [
                    {"id": "rh1", "title": "RH1", "create_time": 1700000100, "likes": 100},
                    {"id": "rh2", "title": "RH2", "create_time": 1700000200, "likes": 100},
                    {"id": "w_same", "title": "RealSame", "create_time": 1700000300, "likes": 4500},
                ],
            }
        ],
    }

    tok = "ac17_sync_tok"
    hdr = {"Authorization": f"Bearer {tok}"}

    # Order 1: Demo + Mock scan -> Real Sync -> Clear Demo
    cl1, c1 = make_client(sub_dir="ac17_ord1", worker_api_token=tok, collector_mode="mock")
    assert cl1.post("/api/v1/works/import", json=demo_payload).status_code == 200
    c1.scan_service.enqueue_scan("all", "manual")
    c1.scan_service.process_one_pending_scan()
    assert cl1.post("/api/v1/sync/import", headers=hdr, json=real_payload).status_code == 200

    with c1.db.read_connection() as conn:
        both_rows = conn.execute("SELECT is_demo, likes FROM works WHERE platform_work_id = 'w_same' ORDER BY is_demo").fetchall()
        assert [(r["is_demo"], r["likes"]) for r in both_rows] == [(0, 4500), (1, 888888)]

    assert cl1.post("/api/v1/settings/demo/clear?confirm=true").status_code == 200

    # Order 2: Real Sync + Mock scan -> Demo -> Clear Demo
    cl2, c2 = make_client(sub_dir="ac17_ord2", worker_api_token=tok, collector_mode="mock")
    assert cl2.post("/api/v1/sync/import", headers=hdr, json=real_payload).status_code == 200
    c2.scan_service.enqueue_scan("all", "manual")
    c2.scan_service.process_one_pending_scan()
    assert cl2.post("/api/v1/works/import", json=demo_payload).status_code == 200
    assert cl2.post("/api/v1/settings/demo/clear?confirm=true").status_code == 200

    # Assert 100% identical real state in both databases!
    for container in (c1, c2):
        with container.db.read_connection() as conn:
            u_real = conn.execute("SELECT * FROM creators WHERE is_demo = 0 AND platform_id = 'u_same'").fetchone()
            assert u_real["followers"] == 20000
            snaps = conn.execute("SELECT followers FROM creator_snapshots WHERE creator_id = ?", (u_real["id"],)).fetchall()
            assert len(snaps) == 1 and snaps[0]["followers"] == 20000
            w_real = conn.execute("SELECT * FROM works WHERE is_demo = 0 AND platform_work_id = 'w_same'").fetchone()
            assert w_real["likes"] == 4500
            assert w_real["frozen_baseline"] == 100.0
            assert w_real["r_value"] == 45.00
            assert w_real["m_value"] == 0.225
            assert w_real["grade"] == "T2"
            q_cnt = conn.execute("SELECT COUNT(*) FROM analysis_queue WHERE work_id = ?", (w_real["id"],)).fetchone()[0]
            assert q_cnt == 3


def test_ac18_null_watermark_manual_promotion_and_lifecycle(make_client) -> None:
    # 1) Order-independent 10-post initial batch import (forward vs reverse)
    ten_posts = [
        {"id": f"ord_{i:02d}", "title": f"P{i}", "create_time": 1700000000 + i * 100, "likes": 100 * (i + 1)}
        for i in range(10)
    ]
    cl_fwd, _ = make_client(sub_dir="ac18_fwd")
    cl_rev, _ = make_client(sub_dir="ac18_rev")
    cl_fwd.post(
        "/api/v1/works/import",
        json={"is_demo": False, "creators": [{"platform": "douyin", "platform_id": "u10", "followers": 10000, "posts": ten_posts}]},
    )
    cl_rev.post(
        "/api/v1/works/import",
        json={"is_demo": False, "creators": [{"platform": "douyin", "platform_id": "u10", "followers": 10000, "posts": list(reversed(ten_posts))}]},
    )
    fwd_map = {w["platform_work_id"]: (w["frozen_baseline"], w["grade"]) for w in cl_fwd.get("/api/v1/works").json()["items"]}
    rev_map = {w["platform_work_id"]: (w["frozen_baseline"], w["grade"]) for w in cl_rev.get("/api/v1/works").json()["items"]}
    assert fwd_map == rev_map

    # 2) Partial failure batch scan -> `completed_with_errors` + NULL watermark manual creator first scan updates followers!
    client, c = make_client(sub_dir="ac18_main", collector_mode="live", tikhub_api_key="tk_18", l1_mode="mock")
    for pid in ("u_ok_1", "u_ok_2", "u_err_3"):
        r = client.post("/api/v1/creators", json={"platform": "douyin", "platform_id": pid, "name": pid, "followers": 0})
        assert r.status_code == 201 and r.json()["last_observed_at"] is None

    class PartialCollector:
        is_demo_target = 0

        def fetch_creator_posts(self, platform, platform_id, max_pages=3, existing_name="", existing_followers=0):
            if platform_id == "u_err_3":
                raise RuntimeError("upstream_timeout_504")
            return FetchResult(
                observed_at=c.clock.now_shanghai_iso(),
                account=StandardizedAccount(name=platform_id, followers=25000),
                posts=[StandardizedPost(id=f"{platform_id}_p1", title="T", create_time=1700000100, likes=200)],
            )

    c.scan_service._collector_factory = lambda drv: PartialCollector()
    c.scan_service.enqueue_scan("all", "manual")
    scan_res = c.scan_service.process_one_pending_scan()
    assert scan_res is not None and scan_res["status"] == "completed_with_errors"
    assert scan_res["success_count"] == 2 and scan_res["error_count"] == 1

    # Verify NULL-watermark manual creator updated followers to 25,000 on first scan!
    u_ok_1 = next(x for x in client.get("/api/v1/creators").json()["items"] if x["platform_id"] == "u_ok_1")
    assert u_ok_1["followers"] == 25000 and u_ok_1["last_observed_at"] is not None

    # 3) Watermark anti-regression & true downward adjustment on W_obs:
    # Seed 3 history [100, 100, 100]
    client.post(
        "/api/v1/works/import",
        json={
            "batch_id": "b0_hist",
            "observed_at": "2026-12-09T09:00:00+08:00",
            "is_demo": False,
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "u_obs",
                    "name": "ObsCreator",
                    "followers": 20000,
                    "posts": [
                        {"id": "oh1", "title": "H1", "create_time": 1700000100, "likes": 100},
                        {"id": "oh2", "title": "H2", "create_time": 1700000200, "likes": 100},
                        {"id": "oh3", "title": "H3", "create_time": 1700000300, "likes": 100},
                    ],
                }
            ],
        },
    )

    def _send_w_obs(bid: str | None, obs: str | None, likes: int):
        return client.post(
            "/api/v1/works/import",
            json={
                "batch_id": bid,
                "observed_at": obs,
                "is_demo": False,
                "creators": [
                    {
                        "platform": "douyin",
                        "platform_id": "u_obs",
                        "followers": 20000,
                        "posts": [{"id": "W_obs", "title": "W_obs", "create_time": 1700000400, "likes": likes}],
                    }
                ],
            },
        )

    # A (10:00, likes=100) -> B (14:00, likes=4500 -> T2, L1 consumed, L2 stays pending)
    assert _send_w_obs("b1", "2026-12-09T10:00:00+08:00", 100).status_code == 200
    assert _send_w_obs("b2", "2026-12-09T14:00:00+08:00", 4500).status_code == 200
    c.l1_service.drain_runnable_queue(max_tasks=5)

    # Replay A (same batch_id='b1') AND late different batch_id ('b_late', 10:00, likes=100) -> NO regression!
    assert _send_w_obs("b1", None, 100).json()["deduplicated_batch"] is True
    assert _send_w_obs("b_late", "2026-12-09T10:00:00+08:00", 100).status_code == 200

    with c.db.read_connection() as conn:
        w_b = conn.execute("SELECT * FROM works WHERE platform_work_id = 'W_obs'").fetchone()
        snap_b = conn.execute("SELECT likes, grade FROM work_snapshots WHERE work_id = ?", (w_b["id"],)).fetchone()
        assert w_b["likes"] == 4500 and w_b["grade"] == "T2"
        assert snap_b["likes"] == 4500 and snap_b["grade"] == "T2"

    # True newer downward adjustment C (batch_id='b3', 18:00, likes=150) -> updates current & snapshot to 150 (ordinary),
    # keeps frozen_baseline=100.0 & completed L1, cancels pending auto L2!
    assert _send_w_obs("b3", "2026-12-09T18:00:00+08:00", 150).status_code == 200
    with c.db.read_connection() as conn:
        w_c = conn.execute("SELECT * FROM works WHERE platform_work_id = 'W_obs'").fetchone()
        snap_c = conn.execute("SELECT likes, grade FROM work_snapshots WHERE work_id = ?", (w_c["id"],)).fetchone()
        assert w_c["frozen_baseline"] == 100.0
        assert w_c["likes"] == 150 and w_c["grade"] == "ordinary"
        assert snap_c["likes"] == 150 and snap_c["grade"] == "ordinary"
        assert conn.execute("SELECT COUNT(*) FROM analyses WHERE work_id = ? AND level = 'L1'", (w_c["id"],)).fetchone()[0] == 1
        l2_q = conn.execute("SELECT status FROM analysis_queue WHERE work_id = ? AND task_type = 'L2'", (w_c["id"],)).fetchone()
        assert l2_q["status"] == "cancelled"

    # 4) Research asset lifecycle protection: C_real (W_ord, W_man, W_sop + S_real) + Demo load/clear
    client.post(
        "/api/v1/works/import",
        json={
            "is_demo": False,
            "creators": [
                {
                    "platform": "xhs",
                    "platform_id": "C_real",
                    "name": "RealProtectedAuthor",
                    "followers": 20000,
                    "posts": [
                        {"id": "W_ord", "title": "OrdinaryWork", "create_time": 1700000100, "likes": 100, "content_type": "图文"},
                        {"id": "W_man", "title": "ManualTrWork", "create_time": 1700000200, "likes": 120, "content_type": "视频"},
                        {"id": "W_sop", "title": "SopLinkedWork", "create_time": 1700000300, "likes": 4500, "content_type": "图文"},
                    ],
                }
            ],
        },
    )
    with c.db.read_connection() as conn:
        c_real_id = conn.execute("SELECT id FROM creators WHERE platform_id = 'C_real'").fetchone()["id"]
        w_ord_id = conn.execute("SELECT id FROM works WHERE platform_work_id = 'W_ord'").fetchone()["id"]
        w_man_id = conn.execute("SELECT id FROM works WHERE platform_work_id = 'W_man'").fetchone()["id"]
        w_sop_id = conn.execute("SELECT id FROM works WHERE platform_work_id = 'W_sop'").fetchone()["id"]

    client.put(f"/api/v1/works/{w_man_id}/transcript", json={"content": "珍贵人工逐字稿"})
    s_real = client.post(
        "/api/v1/sop",
        json={"title": "S_real长青模式", "life": "长青", "platforms": ["xhs"], "primary_work_id": w_sop_id},
    ).json()

    # Disable C_real -> works & SOP untouched
    assert client.patch(f"/api/v1/creators/{c_real_id}", json={"is_active": False}).status_code == 200

    # Load demo data twice -> idempotent, zero duplicates
    client.post("/api/v1/settings/demo/load")
    client.post("/api/v1/settings/demo/load")
    with c.db.read_connection() as conn:
        demo_c_cnt = conn.execute("SELECT COUNT(*) FROM creators WHERE is_demo = 1").fetchone()[0]
        assert demo_c_cnt == 3

    # Cancel demo clear (missing confirm=true -> 400, zero change) -> then confirm demo clear (only deletes is_demo=1)
    assert client.get("/api/v1/settings/demo/clear-preview").status_code == 200
    assert client.post("/api/v1/settings/demo/clear").status_code == 400
    assert client.post("/api/v1/settings/demo/clear?confirm=true").status_code == 200
    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM creators WHERE is_demo = 1").fetchone()[0] == 0

    # Preview & confirm delete C_real -> W_ord deleted, while S_real, W_man, W_sop and their Work Detail pages survive!
    prev = client.get(f"/api/v1/creators/{c_real_id}/delete-preview").json()
    assert prev["ordinary_works_to_delete"] == 1 and prev["protected_works_to_preserve"] == 2
    assert client.delete(f"/api/v1/creators/{c_real_id}").status_code == 400  # Without confirm
    del_resp = client.delete(f"/api/v1/creators/{c_real_id}?confirm=true")
    assert del_resp.status_code == 200

    assert client.get(f"/api/v1/works/{w_ord_id}").status_code == 404
    assert client.get(f"/api/v1/works/{w_man_id}").status_code == 200
    assert client.get(f"/api/v1/works/{w_sop_id}").status_code == 200
    assert client.get(f"/api/v1/sop/{s_real['id']}").status_code == 200
    assert client.get(f"/api/v1/sop/{s_real['id']}").json()["source_works"][0]["work_available"] is True
