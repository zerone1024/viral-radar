from __future__ import annotations

from app.core.safe_media import validate_platform_work_url
from app.transcripts.base import TranscriptExtractionResult


class MockTranscriptExtractor:
    """Offline mock transcript extractor for demo mode and mock tests."""

    def extract(self, platform: str, work_url: str, title: str = "") -> TranscriptExtractionResult:
        if work_url:
            validate_platform_work_url(platform, work_url)
        headline = title or "本期核心选题"
        text = (
            f"【开场钩子】很多人以为{headline[:28]}靠的是运气，其实背后有一套完全可复用的三步结构。\n"
            "【核心展开】第一步，在前三秒打破常规直觉；第二步，用一组对比数据建立信任锚点；"
            "第三步，给出普通人今晚就能照着做的最小行动清单。\n"
            "【结尾互动】把这条先收藏起来，下次做同类型选题直接套用。"
        )
        return TranscriptExtractionResult(
            content=text,
            source="mock",
            language="zh",
            duration_sec=58.0,
        )
