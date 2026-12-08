from __future__ import annotations

from app.collectors.base import FetchResult, StandardizedAccount, StandardizedPost
from app.core.clock import Clock


class MockCollector:
    """Deterministic simulation collector strictly scoped to is_demo = 1 creators (AC-4).
    Produces 5 deterministic works per creator: 4 routine works (100 metric) + 1 boom work (4,500 metric).
    """

    is_demo_target: int = 1

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or Clock()

    def fetch_creator_posts(
        self,
        platform: str,
        platform_id: str,
        max_pages: int = 3,
        existing_name: str = "",
        existing_followers: int = 0,
    ) -> FetchResult:
        now_iso = self._clock.now_shanghai_iso()
        base_epoch = 1_733_700_000
        followers = existing_followers if existing_followers > 0 else 20_000
        name = existing_name or f"演示创作者_{platform}_{platform_id}"

        def _make_url(wid: str) -> str:
            if platform == "douyin":
                return f"https://www.douyin.com/video/{wid}"
            if platform == "xhs":
                return f"https://www.xiaohongshu.com/explore/{wid}"
            return f"https://www.youtube.com/watch?v={wid}"

        content_type = "图文" if platform == "xhs" else "视频"
        posts: list[StandardizedPost] = []
        for idx in range(1, 5):
            wid = f"demo_{platform}_{platform_id}_p{idx}"
            posts.append(
                StandardizedPost(
                    id=wid,
                    title=f"[{platform.upper()}] 日常更新选题 #{idx}（{name}）",
                    create_time=base_epoch + idx * 3600,
                    likes=100,
                    comments=12,
                    collects=0,
                    shares=5,
                    views=100 if platform == "youtube" else None,
                    content_type=content_type,
                    cover_url="",
                    work_url=_make_url(wid),
                )
            )

        boom_id = f"demo_{platform}_{platform_id}_boom5"
        posts.append(
            StandardizedPost(
                id=boom_id,
                title=f"[{platform.upper()}] 10倍反常识结构拆解：为什么大多数选题一开始就错了？（{name}）",
                create_time=base_epoch + 5 * 3600,
                likes=4500,
                comments=380,
                collects=0,
                shares=620,
                views=4500 if platform == "youtube" else None,
                content_type="视频" if platform != "xhs" else "图文",
                cover_url="",
                work_url=_make_url(boom_id),
            )
        )

        return FetchResult(
            observed_at=now_iso,
            account=StandardizedAccount(name=name, followers=followers),
            posts=posts,
        )
