#!/usr/bin/env python3
"""Cross-platform zero-dependency downloader for sherpa-onnx SenseVoice INT8 + Silero VAD models.

Works identically on macOS, Windows, and Linux:
    python3 scripts/download_sensevoice.py
"""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys
import tarfile
import urllib.request

SILERO_VAD_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
SENSEVOICE_TAR_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09.tar.bz2"
)
SENSEVOICE_DIR_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
PUNCT_TAR_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/punctuation-models/"
    "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8.tar.bz2"
)
PUNCT_DIR_NAME = "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8"


def _download_file(url: str, dest: Path) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    print(f"Downloading {url} -> {dest}")
    req = urllib.request.Request(url, headers={"User-Agent": "viral-radar-model-downloader/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 256)
    tmp.replace(dest)


def main() -> int:
    parser = argparse.ArgumentParser(description="Download SenseVoice INT8 + Silero VAD ONNX models for Viral Radar")
    parser.add_argument(
        "--dest",
        default=str(Path.home() / ".cache" / "viral-radar" / "models"),
        help="Target directory for ONNX models (default: ~/.cache/viral-radar/models)",
    )
    args = parser.parse_args()

    dest_root = Path(args.dest).expanduser().resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    vad_path = dest_root / "silero_vad.onnx"
    if not vad_path.is_file():
        _download_file(SILERO_VAD_URL, vad_path)
    else:
        print(f"Already present: {vad_path}")

    sv_dir = dest_root / SENSEVOICE_DIR_NAME
    if not (sv_dir / "model.int8.onnx").is_file() or not (sv_dir / "tokens.txt").is_file():
        archive_path = dest_root / f"{SENSEVOICE_DIR_NAME}.tar.bz2"
        _download_file(SENSEVOICE_TAR_URL, archive_path)
        print(f"Extracting {archive_path} ...")
        with tarfile.open(archive_path, "r:bz2") as tf:
            tf.extractall(dest_root)
        archive_path.unlink(missing_ok=True)
    else:
        print(f"Already present: {sv_dir}")

    punct_dir = dest_root / PUNCT_DIR_NAME
    if not (punct_dir / "model.int8.onnx").is_file():
        punct_archive = dest_root / f"{PUNCT_DIR_NAME}.tar.bz2"
        _download_file(PUNCT_TAR_URL, punct_archive)
        print(f"Extracting {punct_archive} ...")
        with tarfile.open(punct_archive, "r:bz2") as tf:
            tf.extractall(dest_root)
        punct_archive.unlink(missing_ok=True)
    else:
        print(f"Already present: {punct_dir}")

    print("\nSenseVoice + Silero VAD + CT-Transformer Punctuation ready! Add these lines to your .env:")
    print(f"SENSEVOICE_MODEL_DIR={sv_dir}")
    print(f"SILERO_VAD_MODEL={vad_path}")
    print("FFMPEG_BIN=ffmpeg")
    return 0


if __name__ == "__main__":
    sys.exit(main())
