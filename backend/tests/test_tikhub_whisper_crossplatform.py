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
from app.transcripts.tikhub_local_whisper import TikHubLocalWhisperExtractor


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
