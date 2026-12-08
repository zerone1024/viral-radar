from __future__ import annotations

from dataclasses import dataclass


IMAGE_ONLY_CONTENT_TYPES: frozenset[str] = frozenset({"图文", "image", "note", "carousel"})


def is_image_only_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    return content_type.strip().lower() in {s.lower() for s in IMAGE_ONLY_CONTENT_TYPES}


@dataclass
class TranscriptExtractionResult:
    content: str
    source: str  # 'paraformer' | 'whisper' | 'mock'
    language: str = "zh"
    duration_sec: float | None = None


class TranscriptExtractionError(RuntimeError):
    """Raised when transcript extraction fails."""
