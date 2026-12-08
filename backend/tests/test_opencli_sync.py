from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.conftest import REPO_ROOT


def _load_opencli_sync_module():
    spec = importlib.util.spec_from_file_location("opencli_sync_cli", REPO_ROOT / "scripts" / "opencli_sync.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


THREE_PLATFORM_OPENCLI_FIXTURE = {
    "creators": [
        {
            "platform": "douyin",
            "creator_id": "MS4wLjABAAAA_opencli_dy01",
            "profile_response": {
                "ok": True,
                "data": {"nickname": "OpenCLI抖音测评号", "follower_count": "2.0万"},
            },
            "response": {
                "ok": True,
                "data": {
                    "videos": [
                        {"aweme_id": "dy_oc_1", "desc": "日常1", "create_time": 1733600100, "digg_count": 100, "comment_count": 10},
                        {"aweme_id": "dy_oc_2", "desc": "日常2", "create_time": 1733600200, "digg_count": 100, "comment_count": 12},
                        {"aweme_id": "dy_oc_3", "desc": "日常3", "create_time": 1733600300, "digg_count": 100, "comment_count": 15},
                        {"aweme_id": "dy_oc_boom", "desc": "抖音OpenCLI爆款视频", "create_time": 1733600400, "digg_count": 5000, "comment_count": 410},
                    ]
                },
            },
        },
        {
            "platform": "xiaohongshu",
            "creator_id": "65f00a1b2c3d4e",
            "response": {
                "ok": True,
                "data": {
                    "user": {"nickname": "OpenCLI小红书博主", "fans": "1.5万"},
                    "notes": [
                        {"note_id": "xhs_oc_1", "display_title": "笔记1", "time": 1733600100, "likes": 80, "collects": 20, "type": "normal"},
                        {"note_id": "xhs_oc_2", "display_title": "笔记2", "time": 1733600200, "likes": 70, "collects": 30, "type": "normal"},
                        {"note_id": "xhs_oc_boom", "display_title": "小红书OpenCLI爆款图文", "time": 1733600500, "likes": 3200, "collects": 2800, "type": "normal"},
                    ],
                },
            },
        },
        {
            "platform": "youtube",
            "creator_id": "UC_opencli_yt_channel",
            "response": {
                "ok": True,
                "data": {
                    "channel": {"title": "OpenCLI YT Lab", "subscriber_count": "30K subscribers"},
                    "videos": [
                        {"video_id": "yt_oc_1", "title": "YT Routine 1", "view_count": "1,000 views", "published_time": "5 days ago"},
                        {"video_id": "yt_oc_2", "title": "YT Routine 2", "view_count": "1,000 views", "published_time": "3 days ago"},
                        {"video_id": "yt_oc_boom", "title": "YT OpenCLI Viral Deep Dive", "view_count": "25K views", "published_time": "1 day ago"},
                    ],
                },
            },
            "video_details": {
                "yt_oc_boom": {
                    "ok": True,
                    "data": {
                        "view_count": 26500,
                        "like_count": 6200,
                        "comment_count": 310,
                        "published_at": "2026-12-08T12:00:00Z",
                    },
                }
            },
            "transcripts": {
                "yt_oc_boom": {
                    "ok": True,
                    "data": {
                        "segments": [
                            {"text": "Welcome back to OpenCLI YT Lab."},
                            {"text": "Here is the exact 3-step scoring architecture."},
                        ]
                    },
                }
            },
        },
    ]
}


def test_opencli_sync_three_platform_fixtures_login_wall_dry_run_and_e2e_push(
    make_client, tmp_path: Path, monkeypatch
) -> None:
    mod = _load_opencli_sync_module()

    # 1) Validate creator ID format & reject flag-injection starting with '-'
    with pytest.raises(mod.OpenCLISyncError):
        mod.validate_creator_identifier("douyin", "--malicious-flag")
    with pytest.raises(mod.OpenCLISyncError):
        mod.validate_creator_identifier("xhs", "-rf")
    with pytest.raises(mod.OpenCLISyncError):
        mod.validate_video_identifier("--exec=rm")

    # 2) Xiaohongshu login-wall / risk-control detection -> exits safely with code 3 and makes ZERO HTTP pushes
    login_wall_fixture = tmp_path / "xhs_login_wall.json"
    login_wall_fixture.write_text(
        json.dumps(
            {
                "platform": "xiaohongshu",
                "creator_id": "65f00a1b2c3d4e",
                "response": {"ok": False, "code": 300012, "error": "未登录或触发滑块验证码风控，请先登录 Chrome"},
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

    # 3) Verify live subprocess mode strictly enforces `shell=False` and never leaks WORKER_API_TOKEN
    recorded_cmds: list[tuple[list[str], bool]] = []

    def fake_opencli_runner(cmd, **kwargs):
        recorded_cmds.append((list(cmd), bool(kwargs.get("shell"))))
        assert kwargs.get("shell") is False
        if cmd[1:3] == ["douyin", "user-videos"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"ok": True, "data": {"videos": [{"aweme_id": "v1", "desc": "D1", "create_time": 1733600100, "digg_count": 200}]}}),
                "",
            )
        if cmd[1:3] == ["douyin", "profile"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"ok": True, "data": {"nickname": "LiveCLIUser", "follower_count": 12000}}),
                "",
            )
        raise AssertionError(f"Unexpected cmd: {cmd}")

    out_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_buf)
    rc_dry = mod.main(
        [
            "--platform", "douyin",
            "--creator-id", "MS4wLjABAAAA_live_test",
            "--fetch-profile",
            "--dry-run",
        ],
        runner=fake_opencli_runner,
    )
    assert rc_dry == 0
    assert len(recorded_cmds) == 2 and all(is_shell is False for _, is_shell in recorded_cmds)
    dry_json = json.loads(out_buf.getvalue())
    assert dry_json["creators_payload"]["items"][0]["followers"] == 12000
    assert "SENTINEL_OPENCLI_TOK_777" not in out_buf.getvalue()

    # 4) End-to-end offline 3-platform fixture push into live backend `/api/v1/sync/creators`, `/sync/works`, `/sync/transcripts`!
    fixture_file = tmp_path / "opencli_3plat.json"
    fixture_file.write_text(json.dumps(THREE_PLATFORM_OPENCLI_FIXTURE, ensure_ascii=False), encoding="utf-8")

    token = "SENTINEL_OPENCLI_TOK_777"
    client, c = make_client(sub_dir="opencli_e2e", worker_api_token=token, l1_mode="mock", transcript_mode="mock")

    def bridge_post(url: str, tok: str, payload: dict, timeout: float = 30.0):
        path = "/api/" + url.split("/api/", 1)[1]
        resp = client.post(path, headers={"Authorization": f"Bearer {tok}"}, json=payload)
        return resp.status_code, resp.json()

    mod.post_sync_json = bridge_post

    sync_out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", sync_out)
    rc_push = mod.main(
        [
            "--fixture", str(fixture_file),
            "--server", "http://local-radar",
            "--token", "env:WORKER_API_TOKEN",
            "--batch-id", "opencli_test_batch_01",
            "--observed-at", "2026-12-09T20:30:00+08:00",
        ]
    )
    assert rc_push == 0
    assert token not in sync_out.getvalue()
    push_summary = json.loads(sync_out.getvalue())
    assert push_summary["status"] == "synced"
    assert push_summary["creators_sync"]["creators_synced"] == 3
    assert push_summary["works_sync"]["works_upserted"] == 10
    assert push_summary["works_sync"]["booms_found"] == 3
    assert push_summary["transcripts_sync"]["transcripts_synced"] == 1

    # Verify all 3 platform booms scored & entered queues, and YouTube synced transcript is persisted in DB!
    booms = client.get("/api/v1/works?booms_only=true&include_demo=false").json()["items"]
    assert {b["platform_work_id"] for b in booms} == {"dy_oc_boom", "xhs_oc_boom", "yt_oc_boom"}

    yt_boom = next(b for b in booms if b["platform_work_id"] == "yt_oc_boom")
    yt_detail = client.get(f"/api/v1/works/{yt_boom['id']}").json()
    assert yt_detail["work"]["views"] == 26500
    assert yt_detail["work"]["likes"] == 6200
    assert yt_detail["transcript"]["status"] == "completed"
    assert "3-step scoring architecture" in yt_detail["transcript"]["content"]
