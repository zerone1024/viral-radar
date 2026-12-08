from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.conftest import REPO_ROOT

UPSTREAM_FIXTURE_PATH = REPO_ROOT / "backend" / "tests" / "fixtures" / "opencli_upstream_5ee6512a_three_platforms.json"


def _load_opencli_sync_module():
    spec = importlib.util.spec_from_file_location("opencli_sync_cli", REPO_ROOT / "scripts" / "opencli_sync.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_opencli_sync_authentic_5ee6512a_formats_live_orchestration_and_e2e_push(
    make_client, tmp_path: Path, monkeypatch
) -> None:
    """[P0-05] Verify authentic `jackwener/OpenCLI@5ee6512a` 3-platform formats:
    1. YouTube `channel` & `video` `{field, value}` rows, pipe-delimited URL extraction, live `channel -> video -> transcript`
       subcommand orchestration, `EMPTY_RESULT` subtitle graceful skip, and unknown (`""` -> `None`) vs genuine zero (`"0"` -> `0`);
    2. Douyin `user-videos` (`^MS4wLjABAAAA[A-Za-z0-9_-]{8,256}$`) + arg-free `opencli douyin profile` array response,
       attaching followers ONLY on identity match and preserving existing DB followers on mismatch;
    3. Xiaohongshu `user` array response with unknown followers (`None`) preserving pre-existing DB followers, plus `AUTH_REQUIRED` / `LOGIN_WALL` exit 3;
    4. Unrecognized non-empty payload rejection (`OpenCLISyncError`).
    """
    mod = _load_opencli_sync_module()

    # 1) Validate creator ID format & reject flag-injection or malformed Douyin sec_uid
    with pytest.raises(mod.OpenCLISyncError):
        mod.validate_creator_identifier("douyin", "--malicious-flag")
    with pytest.raises(mod.OpenCLISyncError):
        mod.validate_creator_identifier("douyin", "not_a_valid_sec_uid")
    with pytest.raises(mod.OpenCLISyncError):
        mod.validate_creator_identifier("xhs", "-rf")
    with pytest.raises(mod.OpenCLISyncError):
        mod.validate_video_identifier("--exec=rm")

    # 2) Unrecognized non-empty payload shapes MUST raise OpenCLISyncError (never silently return 0 posts!)
    with pytest.raises(mod.OpenCLISyncError):
        mod.parse_youtube_opencli(
            "UC_bad_shape",
            {"ok": True, "data": [{"unexpected_col": "abc", "other": 123}]},
            anchor_epoch=1733700000,
        )
    with pytest.raises(mod.OpenCLISyncError):
        mod.parse_douyin_opencli(
            "MS4wLjABAAAA_bad_shape_01",
            {"ok": True, "data": [{"unexpected_key": 1}]},
            anchor_epoch=1733700000,
        )
    with pytest.raises(mod.OpenCLISyncError):
        mod.parse_xhs_opencli(
            "65f00a1b2c3d4e",
            {"ok": True, "data": {"unexpected_obj": [1, 2, 3]}},
            anchor_epoch=1733700000,
        )

    # 3) Upstream OpenCLI `AUTH_REQUIRED` / login-wall envelope -> exits safely with code 3 and makes ZERO HTTP pushes
    login_wall_fixture = tmp_path / "xhs_login_wall.json"
    login_wall_fixture.write_text(
        json.dumps(
            {
                "platform": "xiaohongshu",
                "creator_id": "65f00a1b2c3d4e",
                "response": {
                    "ok": False,
                    "error": {
                        "code": "AUTH_REQUIRED",
                        "message": "Not logged in or risk control slider triggered",
                        "exitCode": 2,
                    },
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    err_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err_buf)
    monkeypatch.setenv("WORKER_API_TOKEN", "SENTINEL_OPENCLI_TOK_777")
    rc_wall = mod.main(["--fixture", str(login_wall_fixture), "--server", "http://127.0.0.1:9"])
    assert rc_wall == 3
    assert "LOGIN_WALL_ABORT" in err_buf.getvalue()
    assert "SENTINEL_OPENCLI_TOK_777" not in err_buf.getvalue()

    # 4) Live subprocess orchestration test against authentic `jackwener/OpenCLI@5ee6512a` CLI outputs:
    #    - `opencli douyin profile --format json` MUST take NO positional sec_uid arg!
    #    - Mismatched profile uid/nickname leaves followers=None; matched uid attaches followers=12000!
    #    - `opencli youtube channel <id>` `{field, value}` rows trigger `youtube video <vid>` and `youtube transcript <vid>`!
    recorded_cmds: list[list[str]] = []

    def fake_opencli_runner(cmd, **kwargs):
        assert kwargs.get("shell") is False
        recorded_cmds.append(list(cmd))
        sub = cmd[1:-2]  # strip binary and ['--format', 'json']
        if sub == ["douyin", "user-videos", "MS4wLjABAAAA_live_target_1"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": [
                            {"index": 1, "aweme_id": "7440901", "title": "DY V1", "duration": 30, "digg_count": 100},
                            {"index": 2, "aweme_id": "7440902", "title": "DY V2", "duration": 35, "digg_count": 100},
                            {"index": 3, "aweme_id": "7440903", "title": "DY V3", "duration": 40, "digg_count": 100},
                            {"index": 4, "aweme_id": "7440999", "title": "DY Live Boom", "duration": 90, "digg_count": 6000},
                        ],
                    }
                ),
                "",
            )
        if sub == ["douyin", "profile"]:
            # Authentic upstream array response for the logged-in user (uid=555000, NOT matching target unless uid=555000)
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": [
                            {
                                "uid": "555000",
                                "nickname": "MyOwnLoggedInAccount",
                                "follower_count": 12000,
                                "following_count": 10,
                                "aweme_count": 5,
                            }
                        ],
                    }
                ),
                "",
            )
        if sub == ["youtube", "channel", "UC_live_5ee6512a"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": [
                            {"field": "name", "value": "Upstream YT Channel"},
                            {"field": "channelId", "value": "UC_live_5ee6512a"},
                            {"field": "subscribers", "value": "25K subscribers"},
                            {"field": "---", "value": "--- Recent Videos ---"},
                            {
                                "field": "Zero Likes Routine Video",
                                "value": "05:00 | 1,000 views | 4 days ago | https://www.youtube.com/watch?v=yt_live_zero",
                            },
                            {
                                "field": "Hidden Likes Viral Video",
                                "value": "12:10 | 18K views | 1 day ago | https://www.youtube.com/watch?v=yt_live_hidden",
                            },
                        ],
                    }
                ),
                "",
            )
        if sub == ["youtube", "video", "yt_live_zero"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": [
                            {"field": "title", "value": "Zero Likes Routine Video"},
                            {"field": "videoId", "value": "yt_live_zero"},
                            {"field": "views", "value": "0"},
                            {"field": "likes", "value": "0"},
                            {"field": "publishDate", "value": "2026-12-05"},
                        ],
                    }
                ),
                "",
            )
        if sub == ["youtube", "video", "yt_live_hidden"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": [
                            {"field": "title", "value": "Hidden Likes Viral Video"},
                            {"field": "videoId", "value": "yt_live_hidden"},
                            {"field": "views", "value": ""},
                            {"field": "likes", "value": ""},
                            {"field": "publishDate", "value": "2026-12-08"},
                        ],
                    }
                ),
                "",
            )
        if sub == ["youtube", "transcript", "yt_live_zero"]:
            return subprocess.CompletedProcess(
                cmd,
                2,
                json.dumps({"ok": False, "error": {"code": "EMPTY_RESULT", "message": "No subtitles available"}}),
                "",
            )
        if sub == ["youtube", "transcript", "yt_live_hidden"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": [
                            {"timestamp": "0:00", "speaker": "", "text": "Authentic OpenCLI 5ee6512a caption line 1."},
                            {"timestamp": "0:12", "speaker": "", "text": "Authentic caption line 2."},
                        ],
                    }
                ),
                "",
            )
        raise AssertionError(f"Unexpected opencli argv: {cmd}")

    # 4a) Douyin profile identity MISMATCH -> followers must be None (never 12000 from someone else's login, never 0!)
    out_mismatch = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_mismatch)
    rc_mm = mod.main(
        [
            "--platform", "douyin",
            "--creator-id", "MS4wLjABAAAA_live_target_1",
            "--fetch-profile",
            "--dry-run",
        ],
        runner=fake_opencli_runner,
    )
    assert rc_mm == 0
    assert ["opencli", "douyin", "profile", "--format", "json"] in recorded_cmds
    mm_bundle = json.loads(out_mismatch.getvalue())
    assert mm_bundle["creators_payload"]["items"][0]["followers"] is None

    # 4b) Douyin profile identity MATCH (--uid 555000) -> followers attached as 12000!
    out_match = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_match)
    rc_m = mod.main(
        [
            "--platform", "douyin",
            "--creator-id", "MS4wLjABAAAA_live_target_1",
            "--uid", "555000",
            "--fetch-profile",
            "--dry-run",
        ],
        runner=fake_opencli_runner,
    )
    assert rc_m == 0
    m_bundle = json.loads(out_match.getvalue())
    assert m_bundle["creators_payload"]["items"][0]["followers"] == 12000

    # 4c) Live YouTube channel -> video -> transcript orchestration + push to backend preserving pre-existing likes when hidden (`""`)
    token = "SENTINEL_OPENCLI_TOK_777"
    client, _c = make_client(sub_dir="opencli_live_orch", worker_api_token=token, l1_mode="mock", transcript_mode="mock")

    # Pre-seed existing Douyin creator (followers=48000) & existing YouTube video `yt_live_hidden` (likes=3900)
    client.post(
        "/api/v1/creators",
        json={"platform": "douyin", "platform_id": "MS4wLjABAAAA_live_target_1", "name": "PreExistingDY", "followers": 48000},
    )
    client.post(
        "/api/v1/works/import",
        json={
            "observed_at": "2026-12-08T10:00:00+08:00",
            "creators": [
                {
                    "platform": "youtube",
                    "platform_id": "UC_live_5ee6512a",
                    "name": "Upstream YT Channel",
                    "followers": 25000,
                    "posts": [
                        {
                            "id": "yt_live_zero",
                            "title": "Zero Likes Routine Video",
                            "create_time": 1733356800,
                            "views": 500,
                            "likes": 99,
                            "work_url": "https://www.youtube.com/watch?v=yt_live_zero",
                        },
                        {
                            "id": "yt_live_hidden",
                            "title": "Hidden Likes Viral Video",
                            "create_time": 1733616000,
                            "views": 15000,
                            "likes": 3900,
                            "work_url": "https://www.youtube.com/watch?v=yt_live_hidden",
                        },
                    ],
                }
            ],
        },
    )

    def bridge_post(url: str, tok: str, payload: dict, timeout: float = 30.0):
        path = "/api/" + url.split("/api/", 1)[1]
        resp = client.post(path, headers={"Authorization": f"Bearer {tok}"}, json=payload)
        return resp.status_code, resp.json()

    monkeypatch.setattr(mod, "post_sync_json", bridge_post)

    recorded_cmds.clear()
    yt_out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", yt_out)
    rc_yt = mod.main(
        [
            "--platform", "youtube",
            "--creator-id", "UC_live_5ee6512a",
            "--fetch-video-details",
            "--fetch-transcript",
            "--observed-at", "2026-12-09T18:00:00+08:00",
            "--server", "http://local-radar",
        ],
        runner=fake_opencli_runner,
    )
    assert rc_yt == 0
    # Verify both `youtube video` and `youtube transcript` subcommands actually ran for both channel videos!
    assert ["opencli", "youtube", "video", "yt_live_zero", "--format", "json"] in recorded_cmds
    assert ["opencli", "youtube", "video", "yt_live_hidden", "--format", "json"] in recorded_cmds
    assert ["opencli", "youtube", "transcript", "yt_live_zero", "--format", "json"] in recorded_cmds
    assert ["opencli", "youtube", "transcript", "yt_live_hidden", "--format", "json"] in recorded_cmds

    # Verify DB records:
    # - `yt_live_zero` had explicit `"0"` views & `"0"` likes -> updated to genuine 0!
    # - `yt_live_hidden` had `""` unknown detail views (fell back to channel `18K` = 18000) & `""` hidden likes (preserved existing 3900, NOT 0!), plus transcript synced!
    yt_works = {w["platform_work_id"]: w for w in client.get("/api/v1/works?platform=youtube&include_demo=false").json()["items"]}
    assert yt_works["yt_live_zero"]["views"] == 0 and yt_works["yt_live_zero"]["likes"] == 0
    assert yt_works["yt_live_hidden"]["views"] == 18000 and yt_works["yt_live_hidden"]["likes"] == 3900
    hidden_detail = client.get(f"/api/v1/works/{yt_works['yt_live_hidden']['id']}").json()
    assert "Authentic OpenCLI 5ee6512a caption line 1." in hidden_detail["transcript"]["content"]

    # Sync Douyin creator with unmatched profile -> existing DB followers=48000 MUST NOT be overwritten with 0!
    dy_out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", dy_out)
    rc_dy = mod.main(
        [
            "--platform", "douyin",
            "--creator-id", "MS4wLjABAAAA_live_target_1",
            "--fetch-profile",
            "--observed-at", "2026-12-09T18:05:00+08:00",
            "--server", "http://local-radar",
        ],
        runner=fake_opencli_runner,
    )
    assert rc_dy == 0
    dy_creators = client.get("/api/v1/creators?platform=douyin&include_demo=false").json()["items"]
    assert dy_creators[0]["followers"] == 48000

    # 5) End-to-end push of documented 3-platform upstream 5ee6512a fixture file
    sync_out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", sync_out)
    rc_push = mod.main(
        [
            "--fixture", str(UPSTREAM_FIXTURE_PATH),
            "--server", "http://local-radar",
            "--token", "env:WORKER_API_TOKEN",
            "--observed-at", "2026-12-09T20:30:00+08:00",
        ]
    )
    assert rc_push == 0
    assert token not in sync_out.getvalue()
    push_summary = json.loads(sync_out.getvalue())
    assert push_summary["status"] == "synced"
    assert push_summary["creators_sync"]["creators_synced"] == 3
    assert push_summary["works_sync"]["works_upserted"] == 12
    assert push_summary["works_sync"]["booms_found"] == 3
    assert push_summary["transcripts_sync"]["transcripts_synced"] == 1


def test_p0_07_sync_replay_vs_new_observation_cross_day_snapshots_and_retry_session_state(
    make_client, tmp_path: Path, monkeypatch
) -> None:
    """[P0-07] Verify:
    1. Old batch replay on `/api/v1/sync/creators` (even omitting optional `observed_at` after a newer batch B(2000))
       makes ZERO changes (followers stays 2000);
    2. Genuinely new observation C(1000) CAN move followers back to an earlier value (1000);
    3. Identical input with full `create_time` synced on adjacent days gets distinct default `batch_id`s and creates 2 daily `work_snapshots`;
    4. Mid-run failure after `creators` stage + retry via `--state-file` (even with missing `create_time` and no explicit `--observed-at`/`--batch-id`)
       reuses identical `(batch_id, observed_at)` and finishes idempotently.
    """
    mod = _load_opencli_sync_module()
    token = "TOK_P0_07_SYNC"
    client, c = make_client(sub_dir="p0_07_sync", worker_api_token=token)
    headers = {"Authorization": f"Bearer {token}"}

    # 1) A(1000) -> B(2000) -> replay of A(1000) omitting observed_at -> followers MUST stay 2000!
    r_a = client.post(
        "/api/v1/sync/creators",
        headers=headers,
        json={
            "batch_id": "creator-obs-batch-A",
            "items": [{"platform": "douyin", "platform_id": "MS4wLjABAAAA_p007_u1", "name": "U1", "followers": 1000}],
        },
    )
    assert r_a.status_code == 200 and r_a.json()["deduplicated_batch"] is False
    c.clock._override = None  # advance natural/test clock slightly if needed

    r_b = client.post(
        "/api/v1/sync/creators",
        headers=headers,
        json={
            "batch_id": "creator-obs-batch-B",
            "observed_at": "2999-01-01T10:00:05+08:00",
            "items": [{"platform": "douyin", "platform_id": "MS4wLjABAAAA_p007_u1", "name": "U1", "followers": 2000}],
        },
    )
    assert r_b.status_code == 200 and r_b.json()["deduplicated_batch"] is False

    # Replay original batch A WITHOUT observed_at
    r_a_replay = client.post(
        "/api/v1/sync/creators",
        headers=headers,
        json={
            "batch_id": "creator-obs-batch-A",
            "items": [{"platform": "douyin", "platform_id": "MS4wLjABAAAA_p007_u1", "name": "U1", "followers": 1000}],
        },
    )
    assert r_a_replay.status_code == 200 and r_a_replay.json()["deduplicated_batch"] is True
    crow = client.get("/api/v1/creators?platform=douyin&include_demo=false").json()["items"][0]
    assert crow["followers"] == 2000

    # 2) New observation batch C returning to old value 1000 -> MUST update back to 1000!
    r_c_new = client.post(
        "/api/v1/sync/creators",
        headers=headers,
        json={
            "batch_id": "creator-obs-batch-C",
            "observed_at": "2999-01-01T10:05:00+08:00",
            "items": [{"platform": "douyin", "platform_id": "MS4wLjABAAAA_p007_u1", "name": "U1", "followers": 1000}],
        },
    )
    assert r_c_new.status_code == 200 and r_c_new.json()["deduplicated_batch"] is False
    crow_after_c = client.get("/api/v1/creators?platform=douyin&include_demo=false").json()["items"][0]
    assert crow_after_c["followers"] == 1000

    # 3) Identical fixture with explicit publishDate synced on Day 1 and Day 2 -> distinct default batch_ids & 2 daily snapshots!
    day_fixture = tmp_path / "same_input.json"
    day_fixture.write_text(
        json.dumps(
            {
                "platform": "youtube",
                "creator_id": "UC_cross_day_snap",
                "response": {
                    "ok": True,
                    "data": [
                        {"field": "name", "value": "CrossDayYT"},
                        {"field": "subscribers", "value": "10K subscribers"},
                        {"field": "---", "value": "--- Recent Videos ---"},
                        {"field": "Same Video", "value": "05:00 | 2,000 views | https://www.youtube.com/watch?v=yt_same_01"},
                    ],
                },
                "video_details": {
                    "yt_same_01": {
                        "ok": True,
                        "data": [
                            {"field": "videoId", "value": "yt_same_01"},
                            {"field": "views", "value": "2000"},
                            {"field": "likes", "value": "150"},
                            {"field": "publishDate", "value": "2026-12-01"},
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    def bridge_post(url: str, tok: str, payload: dict, timeout: float = 30.0):
        path = "/api/" + url.split("/api/", 1)[1]
        resp = client.post(path, headers={"Authorization": f"Bearer {tok}"}, json=payload)
        return resp.status_code, resp.json()

    monkeypatch.setattr(mod, "post_sync_json", bridge_post)
    monkeypatch.setenv("WORKER_API_TOKEN", token)

    out_d1 = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_d1)
    assert mod.main(["--fixture", str(day_fixture), "--observed-at", "2026-12-09T20:00:00+08:00", "--server", "http://local"]) == 0
    b_d1 = json.loads(out_d1.getvalue())["batch_id"]

    out_d2 = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_d2)
    assert mod.main(["--fixture", str(day_fixture), "--observed-at", "2026-12-10T20:00:00+08:00", "--server", "http://local"]) == 0
    res_d2 = json.loads(out_d2.getvalue())
    assert res_d2["batch_id"] != b_d1
    assert res_d2["works_sync"]["deduplicated_batch"] is False

    yt_w = client.get("/api/v1/works?platform=youtube&include_demo=false").json()["items"][0]
    yt_det = client.get(f"/api/v1/works/{yt_w['id']}").json()
    assert [s["snapshot_date"] for s in yt_det["snapshots"]] == ["2026-12-09", "2026-12-10"]

    # 4) Retry stability with missing `create_time` & per-stage completion via `--state-file`
    no_ctime_fixture = tmp_path / "no_ctime_xhs.json"
    no_ctime_fixture.write_text(
        json.dumps(
            {
                "platform": "xiaohongshu",
                "creator_id": "65f00999888777",
                "followers": 10000,
                "response": {
                    "ok": True,
                    "data": [
                        {"id": "xhs_notime_1", "title": "无时间戳笔记", "type": "normal", "likes": "250", "cover": "", "url": "https://www.xiaohongshu.com/explore/xhs_notime_1"}
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    state_file = tmp_path / "sync_session_state.json"
    call_log: list[str] = []
    fail_works_once = {"should_fail": True}

    def flaky_bridge_post(url: str, tok: str, payload: dict, timeout: float = 30.0):
        path = "/api/" + url.split("/api/", 1)[1]
        call_log.append(path)
        if path == "/api/v1/sync/works" and fail_works_once["should_fail"]:
            fail_works_once["should_fail"] = False
            return 502, {"detail": "simulated_gateway_timeout"}
        resp = client.post(path, headers={"Authorization": f"Bearer {tok}"}, json=payload)
        return resp.status_code, resp.json()

    monkeypatch.setattr(mod, "post_sync_json", flaky_bridge_post)
    err_retry = io.StringIO()
    monkeypatch.setattr(sys, "stderr", err_retry)

    # First run: `creators` succeeds, `works` fails with 502
    rc_try1 = mod.main(["--fixture", str(no_ctime_fixture), "--state-file", str(state_file), "--server", "http://local"])
    assert rc_try1 == 1
    saved_mid = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved_mid["completed"] is False
    assert saved_mid["stages"] == {"creators": True, "works": False, "transcripts": True}
    first_batch_id = saved_mid["batch_id"]
    first_obs_at = saved_mid["observed_at"]

    # Retry run (no --batch-id, no --observed-at): reuses exact `(batch_id, observed_at)`, skips completed `creators` stage, finishes `works`!
    out_try2 = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_try2)
    rc_try2 = mod.main(["--fixture", str(no_ctime_fixture), "--state-file", str(state_file), "--server", "http://local"])
    assert rc_try2 == 0
    res_try2 = json.loads(out_try2.getvalue())
    assert res_try2["batch_id"] == first_batch_id
    assert res_try2["observed_at"] == first_obs_at
    assert call_log == ["/api/v1/sync/creators", "/api/v1/sync/works", "/api/v1/sync/works"]
    saved_done = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved_done["completed"] is True
