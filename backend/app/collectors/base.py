from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class StandardizedPost:
    id: str
    title: str
    create_time: int | None
    likes: int | None
    comments: int = 0
    collects: int = 0
    shares: int = 0
    views: int | None = None
    content_type: str = "视频"
    cover_url: str = ""
    work_url: str = ""


@dataclass
class StandardizedAccount:
    name: str
    followers: int | None = 0
    avatar_url: str = ""
    profile_url: str = ""


@dataclass
class FetchResult:
    observed_at: str
    account: StandardizedAccount
    posts: list[StandardizedPost] = field(default_factory=list)
    partial_errors: list[dict[str, Any]] = field(default_factory=list)


class CollectorProtocol(Protocol):
    is_demo_target: int  # 1 for MockCollector, 0 for TikHubCollector

    def fetch_creator_posts(
        self,
        platform: str,
        platform_id: str,
        max_pages: int = 3,
        existing_name: str = "",
        existing_followers: int = 0,
    ) -> FetchResult: ...
