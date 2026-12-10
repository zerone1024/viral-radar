from __future__ import annotations

import os
from pathlib import Path
import stat
import sys
from typing import Any

import httpx
import pytest

from app.core.config import AppConfig
from app.transcripts.base import TranscriptExtractionError
from app.transcripts.tikhub_dashscope import TikHubDashScopeExtractor
from app.transcripts.tikhub_local_whisper import TikHubLocalWhisperExtractor, _clean_sensevoice_text


def _write_exec_script(path: Path, body: str) -> Path:
    py_file = path.with_suffix(".py")
    py_file.write_text(body.lstrip("\n"), encoding="utf-8")
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_file}" "$@"\n', encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class _StubMediaFetcher:
    def __init__(self, payload: bytes = b"FAKE_MP4_BYTES") -> None:
        self.payload = payload
        self.requested_urls: list[str] = []

    def fetch_bytes(self, url: str, **kwargs: Any) -> tuple[bytes, str]:
        self.requested_urls.append(url)
        return self.payload, "video/mp4"


def test_crossplatform_whisper_readiness_matrix(tmp_path: Path) -> None:
    fake_ffmpeg = _write_exec_script(tmp_path / "ffmpeg", "import sys; sys.exit(0)")
    fake_whisper = _write_exec_script(tmp_path / "whisper", "import sys; sys.exit(0)")
    fake_mlx = _write_exec_script(tmp_path / "mlx_whisper", "import sys; sys.exit(0)")

    # 1. Only TIKHUB_API_KEY set -> False (preserves AC-11 unconfigured behavior)
    cfg_only_tikhub = AppConfig.from_env({"TIKHUB_API_KEY": "tk_test_123"})
    assert cfg_only_tikhub.is_tikhub_local_whisper_ready() is False

    # 2. TIKHUB_API_KEY + WHISPER_API_KEY (zero-GPU / Docker, no ffmpeg needed) -> True
    cfg_api = AppConfig.from_env(
        {
            "TIKHUB_API_KEY": "tk_test_123",
            "WHISPER_API_KEY": "sk_whisper_test",
            "FFMPEG_BIN": str(tmp_path / "missing_ffmpeg"),
        }
    )
    assert cfg_api.is_tikhub_local_whisper_ready() is True

    # 3. TIKHUB_API_KEY + generic WHISPER_CLI_BIN + ffmpeg (Windows / Linux / Intel Mac) -> True
    cfg_cli = AppConfig.from_env(
        {
            "TIKHUB_API_KEY": "tk_test_123",
            "WHISPER_CLI_BIN": str(fake_whisper),
            "WHISPER_CLI_MODEL": "small",
            "FFMPEG_BIN": str(fake_ffmpeg),
        }
    )
    assert cfg_cli.whisper_cli_model == "small"
    assert cfg_cli.is_tikhub_local_whisper_ready() is True

    # 4. TIKHUB_API_KEY + MLX_WHISPER_BIN + ffmpeg (macOS Apple Silicon) -> True
    cfg_mlx = AppConfig.from_env(
        {
            "TIKHUB_API_KEY": "tk_test_123",
            "MLX_WHISPER_BIN": str(fake_mlx),
            "FFMPEG_BIN": str(fake_ffmpeg),
        }
    )
    assert cfg_mlx.is_tikhub_local_whisper_ready() is True

    # 5. CLI configured without valid ffmpeg -> False
    cfg_no_ffmpeg = AppConfig.from_env(
        {
            "TIKHUB_API_KEY": "tk_test_123",
            "WHISPER_CLI_BIN": str(fake_whisper),
            "FFMPEG_BIN": str(tmp_path / "missing_ffmpeg"),
        }
    )
    assert cfg_no_ffmpeg.is_tikhub_local_whisper_ready() is False

    # 6. SenseVoice + Silero VAD directory + ffmpeg -> True
    sv_dir = tmp_path / "sv_model"
    sv_dir.mkdir()
    (sv_dir / "model.int8.onnx").write_bytes(b"ONNX")
    (sv_dir / "tokens.txt").write_text("a 1\n", encoding="utf-8")
    vad_path = tmp_path / "silero_vad.onnx"
    vad_path.write_bytes(b"VAD")
    cfg_sv = AppConfig.from_env(
        {
            "TIKHUB_API_KEY": "tk_test_123",
            "SENSEVOICE_MODEL_DIR": str(sv_dir),
            "FFMPEG_BIN": str(fake_ffmpeg),
        }
    )
    m_path, t_path, v_path = cfg_sv.resolve_sensevoice_paths()
    assert m_path.endswith("model.int8.onnx") and t_path.endswith("tokens.txt") and v_path == str(vad_path)
    assert cfg_sv.is_sensevoice_ready() is True
    assert cfg_sv.is_tikhub_local_whisper_ready() is True


def test_clean_sensevoice_text_and_l2_auto_triggers_transcript(make_client) -> None:
    assert _clean_sensevoice_text("<|zh|><|NEUTRAL|><|Speech|>用 A I 和 G P T 写稿") == "用AI和GPT写稿"

    from app.collectors.base import StandardizedAccount, StandardizedPost

    token = "TOK_L2_AUTO_TR"
    client, c = make_client(sub_dir="l2_auto_tr", transcript_mode="mock", l1_mode="mock", worker_api_token=token)
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_l2_tr",
        account=StandardizedAccount(name="L2AutoTr", followers=20_000),
        posts=[
            StandardizedPost(id="b1", title="Base1", create_time=1700000100, likes=100, content_type="视频", work_url="https://www.douyin.com/video/1"),
            StandardizedPost(id="b2", title="Base2", create_time=1700000200, likes=100, content_type="视频", work_url="https://www.douyin.com/video/2"),
            StandardizedPost(id="b3", title="OrdinaryVideo", create_time=1700000300, likes=120, content_type="视频", work_url="https://www.douyin.com/video/3"),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    with c.db.read_connection() as conn:
        wid = int(conn.execute("SELECT id FROM works WHERE platform_work_id = 'b3'").fetchone()["id"])

    # Triggering L2 on a video with no transcript auto-enqueues transcript extraction first
    resp = client.post(f"/api/v1/works/{wid}/analyze/l2")
    assert resp.status_code == 200
    assert resp.json()["transcript_auto_triggered"] is True

    # L2 waits until transcript completes
    claim1 = client.post("/api/v1/worker/l2/claim", headers={"Authorization": f"Bearer {token}"}, json={"worker_id": "w1", "limit": 5})
    assert claim1.status_code == 200 and claim1.json()["tasks"] == []

    # Drain transcript -> L2 immediately becomes claimable WITH the freshly saved transcript!
    c.transcript_service.drain_runnable_queue(max_tasks=5)
    claim2 = client.post("/api/v1/worker/l2/claim", headers={"Authorization": f"Bearer {token}"}, json={"worker_id": "w1", "limit": 5})
    assert claim2.status_code == 200
    tasks = claim2.json()["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["work"]["id"] == wid
    assert tasks[0]["transcript_status"] == "completed"
    assert isinstance(tasks[0]["transcript"], dict) and len(tasks[0]["transcript"]["content"]) > 0


def test_tikhub_whisper_api_backend_douyin_and_xhs_without_ffmpeg(tmp_path: Path) -> None:
    calls: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), request.headers.get("authorization", "")))
        if request.url.path == "/api/v1/douyin/app/v3/fetch_one_video":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "aweme_detail": {
                            "video": {
                                "duration": 12500,
                                "play_addr": {"url_list": ["https://cdn.example.com/dy_video.mp4"]},
                            }
                        }
                    }
                },
            )
        if request.url.path == "/api/v1/xiaohongshu/app_v2/get_note_info":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "note": {
                            "video": {
                                "duration": 42,
                                "media": {"stream": {"h264": [{"master_url": "https://cdn.example.com/xhs_video.mp4"}]}},
                            }
                        }
                    }
                },
            )
        if request.url.path == "/v1/audio/transcriptions":
            assert request.headers.get("authorization") == "Bearer sk_whisper_api_test"
            return httpx.Response(200, json={"text": "跨平台云端 Whisper API 逐字稿内容"})
        return httpx.Response(404)

    fetcher = _StubMediaFetcher()
    extractor = TikHubLocalWhisperExtractor(
        tikhub_api_key="tk_live_test",
        tikhub_base_url="https://api.tikhub.io",
        media_fetcher=fetcher,  # type: ignore[arg-type]
        whisper_api_key="sk_whisper_api_test",
        whisper_base_url="https://api.openai.com/v1",
        whisper_model="whisper-1",
        ffmpeg_bin=str(tmp_path / "nonexistent_ffmpeg"),
        transport=httpx.MockTransport(handler),
    )

    dy_res = extractor.extract(
        platform="douyin",
        work_url="https://www.douyin.com/video/7400000000000000001",
        platform_work_id="7400000000000000001",
    )
    assert dy_res.source == "whisper"
    assert dy_res.language == "zh"
    assert dy_res.duration_sec == 12.5
    assert dy_res.content == "跨平台云端 Whisper API 逐字稿内容"
    assert fetcher.requested_urls[-1] == "https://cdn.example.com/dy_video.mp4"

    xhs_res = extractor.extract(
        platform="xhs",
        work_url="https://www.xiaohongshu.com/explore/66abcdef1234567890",
        platform_work_id="66abcdef1234567890",
    )
    assert xhs_res.source == "whisper"
    assert xhs_res.duration_sec == 42.0
    assert xhs_res.content == "跨平台云端 Whisper API 逐字稿内容"
    assert fetcher.requested_urls[-1] == "https://cdn.example.com/xhs_video.mp4"


def test_tikhub_generic_whisper_cli_and_mlx_cli_backends(tmp_path: Path) -> None:
    fake_ffmpeg = _write_exec_script(
        tmp_path / "ffmpeg",
        """
import pathlib, sys
out_path = pathlib.Path(sys.argv[-1])
out_path.write_bytes(b"RIFF_FAKE_WAV")
""",
    )
    fake_whisper_cli = _write_exec_script(
        tmp_path / "whisper",
        """
import pathlib, sys
args = sys.argv[1:]
audio = pathlib.Path(args[0])
out_dir = pathlib.Path(args[args.index("--output_dir") + 1])
model = args[args.index("--model") + 1]
assert "--output_format" in args and args[args.index("--output_format") + 1] == "txt"
assert "--condition_on_previous_text" in args and args[args.index("--condition_on_previous_text") + 1] == "False"
(out_dir / f"{audio.stem}.txt").write_text(f"generic_cli:{model}:逐字稿成功", encoding="utf-8")
""",
    )
    fake_mlx_cli = _write_exec_script(
        tmp_path / "mlx_whisper",
        """
import pathlib, sys
args = sys.argv[1:]
out_dir = pathlib.Path(args[args.index("--output-dir") + 1])
out_name = args[args.index("--output-name") + 1]
model = args[args.index("--model") + 1]
assert "--condition-on-previous-text" in args and args[args.index("--condition-on-previous-text") + 1] == "False"
(out_dir / f"{out_name}.txt").write_text(f"mlx_cli:{model}:逐字稿成功", encoding="utf-8")
""",
    )

    def tikhub_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "aweme_detail": {
                        "video": {
                            "duration": 8000,
                            "play_addr": {"url_list": ["https://cdn.example.com/sample.mp4"]},
                        }
                    }
                }
            },
        )

    fetcher = _StubMediaFetcher()

    # Generic cross-platform CLI (Windows / Linux / Intel Mac)
    ext_cli = TikHubLocalWhisperExtractor(
        tikhub_api_key="tk_live_test",
        media_fetcher=fetcher,  # type: ignore[arg-type]
        whisper_cli_bin=str(fake_whisper_cli),
        whisper_cli_model="turbo",
        ffmpeg_bin=str(fake_ffmpeg),
        transport=httpx.MockTransport(tikhub_handler),
    )
    res_cli = ext_cli.extract(
        platform="douyin",
        work_url="https://www.douyin.com/video/7400000000000000002",
        platform_work_id="7400000000000000002",
    )
    assert res_cli.source == "whisper"
    assert res_cli.content == "generic_cli:turbo:逐字稿成功"

    # Apple Silicon MLX CLI
    ext_mlx = TikHubLocalWhisperExtractor(
        tikhub_api_key="tk_live_test",
        media_fetcher=fetcher,  # type: ignore[arg-type]
        mlx_whisper_bin=str(fake_mlx_cli),
        mlx_whisper_model="mlx-community/whisper-large-v3-turbo",
        ffmpeg_bin=str(fake_ffmpeg),
        transport=httpx.MockTransport(tikhub_handler),
    )
    res_mlx = ext_mlx.extract(
        platform="douyin",
        work_url="https://www.douyin.com/video/7400000000000000003",
        platform_work_id="7400000000000000003",
    )
    assert res_mlx.source == "whisper"
    assert res_mlx.content == "mlx_cli:mlx-community/whisper-large-v3-turbo:逐字稿成功"

    # Unconfigured backend raises cleanly without calling network
    ext_none = TikHubLocalWhisperExtractor(
        tikhub_api_key="tk_live_test",
        media_fetcher=fetcher,  # type: ignore[arg-type]
        transport=httpx.MockTransport(tikhub_handler),
    )
    with pytest.raises(TranscriptExtractionError, match="whisper_backend_unconfigured"):
        ext_none.extract(
            platform="douyin",
            work_url="https://www.douyin.com/video/7400000000000000004",
            platform_work_id="7400000000000000004",
        )


def test_tikhub_dashscope_qwen3_asr_flash_and_paraformer_v2(tmp_path: Path) -> None:
    # Readiness check: requires BOTH TIKHUB_API_KEY and DASHSCOPE_API_KEY (preserves AC-11 when unconfigured!)
    assert AppConfig.from_env({"TIKHUB_API_KEY": "tk_1"}).is_tikhub_dashscope_ready() is False
    assert AppConfig.from_env({"DASHSCOPE_API_KEY": "ds_1"}).is_tikhub_dashscope_ready() is False
    cfg_ds = AppConfig.from_env({"TIKHUB_API_KEY": "tk_1", "DASHSCOPE_API_KEY": "ds_1"})
    assert cfg_ds.is_tikhub_dashscope_ready() is True
    assert cfg_ds.dashscope_asr_model == "qwen3-asr-flash-filetrans"

    class _StubVendorFetcher(_StubMediaFetcher):
        def validate_vendor_https_target(self, url: str, **kwargs: Any) -> tuple[str, list[str]]:
            return "dashscope-file-mgr.oss-cn-beijing.aliyuncs.com", ["47.95.1.1"]

    for model_name in ("qwen3-asr-flash-filetrans", "paraformer-v2"):
        submitted_bodies: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/douyin/app/v3/fetch_one_video":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "aweme_detail": {
                                "video": {
                                    "duration": 18000,
                                    "play_addr": {"url_list": ["https://cdn.example.com/dy_video.mp4"]},
                                }
                            }
                        }
                    },
                )
            if path == "/api/v1/uploads":
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "upload_host": "https://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com",
                            "upload_dir": "tmp/asr",
                            "oss_access_key_id": "ak",
                            "signature": "sig",
                            "policy": "pol",
                        }
                    },
                )
            if request.url.host == "dashscope-file-mgr.oss-cn-beijing.aliyuncs.com" and request.method == "POST":
                return httpx.Response(200, text="ok")
            if path == "/api/v1/services/audio/asr/transcription":
                import json as _json

                body = _json.loads(request.content.decode("utf-8"))
                submitted_bodies.append(body)
                return httpx.Response(200, json={"output": {"task_id": f"task_{model_name}", "task_status": "PENDING"}})
            if path == f"/api/v1/tasks/task_{model_name}":
                if model_name.startswith("qwen"):
                    # Mirror real DashScope behavior returning http://*.aliyuncs.com -> must auto-upgrade to https://
                    return httpx.Response(
                        200,
                        json={
                            "output": {
                                "task_status": "SUCCEEDED",
                                "result": {
                                    "transcription_url": "http://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/res.json"
                                },
                            }
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "output": {
                            "task_status": "SUCCEEDED",
                            "results": [
                                {
                                    "transcription_url": "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/res.json"
                                }
                            ],
                        }
                    },
                )
            if request.url.host == "dashscope-result-bj.oss-cn-beijing.aliyuncs.com":
                return httpx.Response(
                    200,
                    json={
                        "properties": {"original_duration_in_milliseconds": 18200},
                        "transcripts": [
                            {
                                "sentences": [
                                    {"text": "2023年，谷歌 DeepMind 团队在论文中提出："},
                                    {"text": "语言建模即压缩，预测即压缩，压缩即智能。"},
                                ]
                            }
                        ],
                    },
                )
            return httpx.Response(404)

        ext = TikHubDashScopeExtractor(
            tikhub_api_key="tk_live_1",
            dashscope_api_key="ds_live_1",
            dashscope_asr_model=model_name,
            ffmpeg_bin=str(tmp_path / "missing_ffmpeg"),
            media_fetcher=_StubVendorFetcher(),  # type: ignore[arg-type]
            http_transport=httpx.MockTransport(handler),
            poll_interval_sec=0.0,
            sleep_fn=lambda _s: None,
        )
        res = ext.extract(
            platform="douyin",
            work_url="https://www.douyin.com/video/7400000000000000010",
            platform_work_id="7400000000000000010",
        )
        assert res.source == "paraformer"
        assert res.duration_sec == 18.2
        assert "DeepMind" in res.content and "压缩即智能" in res.content
        assert len(submitted_bodies) == 1
        if model_name.startswith("qwen"):
            assert "file_url" in submitted_bodies[0]["input"]
        else:
            assert "file_urls" in submitted_bodies[0]["input"]


def test_format_readable_paragraphs_and_llm_proofread_length_guard() -> None:
    from app.transcripts.llm_proofread import format_readable_paragraphs, proofread_transcript_with_llm

    # Never splits mid-sentence! Merges broken acoustic newline inside a sentence.
    broken = "可以把AI送回昨日世界去反复预测已经发生\n了未来，这家公司叫 Abaco。"
    fixed = format_readable_paragraphs(broken, target_chars=20)
    assert "已经发生了未来" in fixed
    assert "\n了未来" not in fixed

    # Proofread succeeds when length is preserved; falls back when LLM tries to summarize (<65% length)
    raw = "对于我来说，飞book5.2号也不好用。2023年，谷歌DEMN同队提出预测即压缩，压缩即智能。他们推出了 Time Portal 时光机。"

    def good_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "对于我来说，GPT-5.2 也不好用。2023年，谷歌 DeepMind 团队提出预测即压缩，压缩即智能。他们推出了 Time Portal 时光机。"
                        }
                    }
                ]
            },
        )

    out_ok = proofread_transcript_with_llm(
        raw,
        title="AI 模型训练原理",
        base_url="https://api.deepseek.com/v1",
        api_key="sk_test",
        model="deepseek-flash",
        transport=httpx.MockTransport(good_handler),
    )
    assert "DeepMind" in out_ok and "GPT-5.2" in out_ok

    def summary_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "简短总结。"}}]})

    out_fallback = proofread_transcript_with_llm(
        raw,
        title="AI 模型训练原理",
        base_url="https://api.deepseek.com/v1",
        api_key="sk_test",
        model="deepseek-flash",
        transport=httpx.MockTransport(summary_handler),
    )
    assert "Time Portal" in out_fallback and out_fallback != "简短总结。"
