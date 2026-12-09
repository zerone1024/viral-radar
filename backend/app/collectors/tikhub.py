from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

import httpx

from app.collectors.base import FetchResult, StandardizedAccount, StandardizedPost
from app.core.clock import Clock

_NUM_UNIT_RE = re.compile(
    r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*([kKmMbBwW万亿]?)"
)
_REL_TIME_EN_RE = re.compile(
    r"(\d+)\s*(second|minute|hour|day|week|month|year)s?\s*ago",
    re.IGNORECASE,
)
_REL_TIME_ZH_RE = re.compile(
    r"(\d+)\s*(秒|分钟|小时|天|周|星期|个月|月|年)前"
)


def parse_localized_count(raw: Any, *, allow_none: bool = False) -> int | None:
    """Parse localized subscriber/view/like strings such as '98.4K subscribers', '9.84万位订阅者',
    '343,369 views', '1.2M', or ints into non-negative int (or None if allow_none and absent).
    """
    if raw is None:
        return None if allow_none else 0
    if isinstance(raw, bool):
        return None if allow_none else 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    text = str(raw).strip()
    if not text:
        return None if allow_none else 0
    low = text.lower()
    if any(tok in low for tok in ("no views", "no likes", "暂无观看", "无观看", "暂无点赞")):
        return 0

    m = _NUM_UNIT_RE.search(text)
    if not m:
        return None if allow_none else 0

    num_str = m.group(1).replace(",", "")
    unit = m.group(2)
    try:
        val = float(num_str)
    except ValueError:
        return None if allow_none else 0

    mult = 1.0
    if unit in ("k", "K"):
        mult = 1_000.0
    elif unit in ("m", "M"):
        mult = 1_000_000.0
    elif unit in ("b", "B"):
        mult = 1_000_000_000.0
    elif unit in ("w", "W", "万"):
        mult = 10_000.0
    elif unit == "亿":
        mult = 100_000_000.0

    return max(0, int(round(val * mult)))


def parse_exact_publish_date(raw: Any) -> int | None:
    """Parse ISO-8601, YYYY-MM-DD, YYYYMMDD, or epoch into UTC Unix seconds."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        v = int(raw)
        return v // 1000 if v > 10_000_000_000 else v
    s = str(raw).strip()
    if not s:
        return None
    if s.isdigit():
        if len(s) == 8:
            try:
                dt = datetime.strptime(s, "%Y%m%d").replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
            except ValueError:
                pass
        v = int(s)
        return v // 1000 if v > 10_000_000_000 else v
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def parse_relative_published_time(raw: Any, anchor_epoch: int) -> int:
    """Fallback relative time parser ('18 hours ago' / '3天前') anchored to current scan epoch."""
    if not raw:
        return anchor_epoch
    text = str(raw).strip()
    if any(k in text.lower() for k in ("just now", "刚刚")):
        return anchor_epoch

    unit_seconds = {
        "second": 1,
        "minute": 60,
        "hour": 3600,
        "day": 86400,
        "week": 7 * 86400,
        "month": 30 * 86400,
        "year": 365 * 86400,
        "秒": 1,
        "分钟": 60,
        "小时": 3600,
        "天": 86400,
        "周": 7 * 86400,
        "星期": 7 * 86400,
        "个月": 30 * 86400,
        "月": 30 * 86400,
        "年": 365 * 86400,
    }
    m_en = _REL_TIME_EN_RE.search(text)
    if m_en:
        qty = int(m_en.group(1))
        sec = unit_seconds[m_en.group(2).lower()]
        return max(0, anchor_epoch - qty * sec)
    m_zh = _REL_TIME_ZH_RE.search(text)
    if m_zh:
        qty = int(m_zh.group(1))
        sec = unit_seconds[m_zh.group(2)]
        return max(0, anchor_epoch - qty * sec)
    return anchor_epoch


def _extract_youtube_initial_data_likes(initial_data: Any) -> int | None:
    """Recursively search YouTube initialData JSON for like button count text."""
    if not isinstance(initial_data, (dict, list)):
        return None
    text_blob = str(initial_data)
    # Match toggleButtonRenderer / segmentedLikeDislikeButtonViewModel accessibility or title
    patterns = [
        r"'likeCount'\s*:\s*'?(\d+)'?",
        r"like this video along with ([0-9,]+)",
        r"'title'\s*:\s*\{'simpleText'\s*:\s*'([0-9,.]+[KMB万亿]?)'\}",
    ]
    for pat in patterns:
        m = re.search(pat, text_blob, re.IGNORECASE)
        if m:
            parsed = parse_localized_count(m.group(1), allow_none=True)
            if parsed is not None:
                return parsed
    return None


class TikHubCollectorError(RuntimeError):
    """Raised when TikHub API key is missing, unauthorized, or upstream response fails."""


class TikHubCollector:
    """Production collector implementing TikHub OpenAPI V5.3.2 registered routes for Douyin, XHS, and YouTube.
    Strictly targets is_demo = 0 real creators and never falls back to Mock data on error.
    """

    is_demo_target: int = 0

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.tikhub.io",
        clock: Clock | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_sec: float = 20.0,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._base_url = (base_url or "https://api.tikhub.io").rstrip("/")
        self._clock = clock or Clock()
        self._transport = transport
        self._timeout_sec = timeout_sec

    def _client(self) -> httpx.Client:
        if not self._api_key:
            raise TikHubCollectorError("tikhub_api_key_unconfigured")
        return httpx.Client(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Accept": "application/json",
            },
            transport=self._transport,
            timeout=self._timeout_sec,
        )

    def _get_json(self, client: httpx.Client, path: str, params: dict[str, Any]) -> dict[str, Any]:
        resp = client.get(path, params=params)
        if resp.status_code != 200:
            raise TikHubCollectorError(f"tikhub_http_{resp.status_code}:{path}")
        payload = resp.json()
        if not isinstance(payload, dict):
            raise TikHubCollectorError(f"tikhub_invalid_json_envelope:{path}")
        code = payload.get("code")
        if code is not None and int(code) not in (0, 200):
            raise TikHubCollectorError(f"tikhub_api_code_{code}:{path}")
        return payload

    def fetch_creator_posts(
        self,
        platform: str,
        platform_id: str,
        max_pages: int = 3,
        existing_name: str = "",
        existing_followers: int = 0,
    ) -> FetchResult:
        with self._client() as client:
            if platform == "douyin":
                return self._fetch_douyin(client, platform_id, max_pages, existing_name, existing_followers)
            if platform == "xhs":
                return self._fetch_xhs(client, platform_id, max_pages, existing_name, existing_followers)
            if platform == "youtube":
                return self._fetch_youtube(client, platform_id, max_pages, existing_name, existing_followers)
            raise TikHubCollectorError(f"unsupported_platform:{platform}")

    def _resolve_douyin_sec_uid(
        self,
        client: httpx.Client,
        raw_identifier: str,
    ) -> tuple[str, str, int | None, str]:
        """Resolve a Douyin sec_uid, profile URL, mobile share link (v.douyin.com), or unique_id (抖音号)
        into `(sec_uid, nickname, followers, avatar_url)`.
        Already-valid `MS4wLjABAAAA...` sec_uids incur zero extra API calls.
        """
        raw = (raw_identifier or "").strip()
        if not raw:
            raise TikHubCollectorError("douyin_empty_identifier")

        if raw.startswith("MS4wLjABAAAA"):
            return raw, "", None, ""

        m_url_sec = re.search(r"douyin\.com/user/(MS4wLjABAAAA[A-Za-z0-9_-]+)", raw)
        if m_url_sec:
            return m_url_sec.group(1), "", None, ""

        m_http = re.search(r"https?://[^\s\"'<>]+", raw)
        if m_http:
            share_url = m_http.group(0)
            payload = self._get_json(
                client,
                "/api/v1/douyin/web/get_sec_user_id",
                {"url": share_url},
            )
            data = payload.get("data")
            sec_uid = ""
            if isinstance(data, str):
                sec_uid = data.strip()
            elif isinstance(data, dict):
                sec_uid = str(data.get("sec_user_id") or data.get("sec_uid") or "").strip()
            if not sec_uid:
                raise TikHubCollectorError(f"douyin_share_url_resolve_failed:{share_url}")
            return sec_uid, "", None, ""

        # Treat as Douyin unique_id (抖音号, e.g., qieman1105)
        payload = self._get_json(
            client,
            "/api/v1/douyin/web/handler_user_profile_v2",
            {"unique_id": raw},
        )
        data = payload.get("data") or {}
        uinfo = (
            data.get("user_info")
            or data.get("user")
            or (data if isinstance(data, dict) else {})
        )
        sec_uid = str(uinfo.get("sec_uid") or uinfo.get("sec_user_id") or "").strip() if isinstance(uinfo, dict) else ""
        if not sec_uid:
            raise TikHubCollectorError(f"douyin_unique_id_not_found:{raw}")
        nickname = str(uinfo.get("nickname") or "").strip()
        raw_followers = uinfo.get("follower_count")
        if raw_followers is None:
            raw_followers = uinfo.get("mplatform_followers_count")
        followers = max(0, int(raw_followers)) if raw_followers is not None else None
        av_list = ((uinfo.get("avatar_thumb") or {}).get("url_list")) or []
        avatar_url = str(av_list[0]) if av_list else ""
        return sec_uid, nickname, followers, avatar_url

    def _fetch_douyin(
        self,
        client: httpx.Client,
        sec_user_id: str,
        max_pages: int,
        existing_name: str,
        existing_followers: int,
    ) -> FetchResult:
        observed_at = self._clock.now_shanghai_iso()
        original_id = (sec_user_id or "").strip()
        resolved_sec_uid, resolved_name, resolved_followers, resolved_avatar = self._resolve_douyin_sec_uid(
            client, original_id
        )
        cursor: int | str = 0
        posts: list[StandardizedPost] = []
        seen_ids: set[str] = set()
        author_name = existing_name
        if resolved_name and (not author_name or author_name == original_id):
            author_name = resolved_name
        followers: int | None = resolved_followers
        avatar_url = resolved_avatar

        for _ in range(max(1, max_pages)):
            payload = self._get_json(
                client,
                "/api/v1/douyin/app/v3/fetch_user_post_videos",
                {
                    "sec_user_id": resolved_sec_uid,
                    "max_cursor": cursor,
                    "count": 20,
                    "sort_type": 0,
                    "channel": "normal",
                },
            )
            data = payload.get("data") or {}
            aweme_list = data.get("aweme_list") or []
            for item in aweme_list:
                wid = str(item.get("aweme_id") or "").strip()
                if not wid or wid in seen_ids:
                    continue
                seen_ids.add(wid)
                author = item.get("author") or {}
                if author.get("nickname") and (not author_name or author_name == original_id):
                    author_name = str(author["nickname"])
                if followers is None:
                    raw_f = author.get("follower_count")
                    if raw_f is None:
                        raw_f = author.get("mplatform_followers_count")
                    if raw_f is not None:
                        followers = max(0, int(raw_f))
                if not avatar_url:
                    av_list = ((author.get("avatar_thumb") or {}).get("url_list")) or []
                    if av_list:
                        avatar_url = str(av_list[0])

                stats = item.get("statistics") or {}
                images = item.get("images") or []
                is_image = bool(images)
                cover = ""
                if is_image and isinstance(images[0], dict):
                    u_list = images[0].get("url_list") or []
                    if u_list:
                        cover = str(u_list[0])
                if not cover:
                    v_cover = ((item.get("video") or {}).get("cover") or {}).get("url_list") or []
                    if v_cover:
                        cover = str(v_cover[0])

                work_url = str(item.get("share_url") or f"https://www.douyin.com/video/{wid}")
                ctime = parse_exact_publish_date(item.get("create_time")) or 0
                posts.append(
                    StandardizedPost(
                        id=wid,
                        title=str(item.get("desc") or ""),
                        create_time=ctime,
                        likes=max(0, int(stats.get("digg_count") or 0)),
                        comments=max(0, int(stats.get("comment_count") or 0)),
                        collects=max(0, int(stats.get("collect_count") or 0)),
                        shares=max(0, int(stats.get("share_count") or 0)),
                        views=None,
                        content_type="图文" if is_image else "视频",
                        cover_url=cover,
                        work_url=work_url,
                    )
                )

            has_more = bool(data.get("has_more"))
            next_cursor = data.get("max_cursor")
            if not has_more or next_cursor is None or next_cursor == cursor:
                break
            cursor = next_cursor

        if followers is None:
            prof = self._get_json(
                client,
                "/api/v1/douyin/app/v3/handler_user_profile",
                {"sec_user_id": resolved_sec_uid},
            )
            user_obj = (prof.get("data") or {}).get("user") or (prof.get("data") or {})
            if user_obj.get("nickname"):
                author_name = str(user_obj["nickname"])
            followers = max(0, int(user_obj.get("follower_count") or user_obj.get("mplatform_followers_count") or existing_followers or 0))
            if not avatar_url:
                av_list = ((user_obj.get("avatar_thumb") or {}).get("url_list")) or []
                if av_list:
                    avatar_url = str(av_list[0])

        return FetchResult(
            observed_at=observed_at,
            account=StandardizedAccount(name=author_name, followers=followers or 0, avatar_url=avatar_url),
            posts=posts,
        )

    def _fetch_xhs(
        self,
        client: httpx.Client,
        user_id: str,
        max_pages: int,
        existing_name: str,
        existing_followers: int,
    ) -> FetchResult:
        observed_at = self._clock.now_shanghai_iso()
        info_payload = self._get_json(
            client,
            "/api/v1/xiaohongshu/app_v2/get_user_info",
            {"user_id": user_id},
        )
        raw_info = info_payload.get("data") or {}
        if isinstance(raw_info.get("data"), dict):
            raw_info = raw_info["data"]
        author_name = str(raw_info.get("nickname") or raw_info.get("name") or existing_name)
        followers = parse_localized_count(raw_info.get("fans", raw_info.get("followers", existing_followers))) or 0
        avatar_url = str(raw_info.get("images") or raw_info.get("imageb") or raw_info.get("avatar") or "")

        cursor = ""
        posts: list[StandardizedPost] = []
        seen_ids: set[str] = set()

        for _ in range(max(1, max_pages)):
            notes_payload = self._get_json(
                client,
                "/api/v1/xiaohongshu/app_v2/get_user_posted_notes",
                {"user_id": user_id, "cursor": cursor},
            )
            ndata = notes_payload.get("data") or {}
            if isinstance(ndata.get("data"), dict):
                ndata = ndata["data"]
            notes = ndata.get("notes") or []
            if not notes:
                break

            for note in notes:
                nid = str(note.get("id") or note.get("note_id") or "").strip()
                if not nid or nid in seen_ids:
                    continue
                seen_ids.add(nid)
                title = str(note.get("display_title") or note.get("title") or note.get("desc") or "")
                ctime = parse_exact_publish_date(note.get("time") or note.get("create_time")) or 0
                likes = parse_localized_count(note.get("likes") if note.get("likes") is not None else note.get("liked_count")) or 0
                comments = parse_localized_count(note.get("comments_count")) or 0
                collects = parse_localized_count(note.get("collected_count")) or 0
                shares = parse_localized_count(note.get("shared_count")) or 0
                ntype = str(note.get("type") or "normal").lower()
                content_type = "视频" if ntype == "video" else "图文"
                cover = ""
                imgs = note.get("images_list") or []
                if imgs and isinstance(imgs[0], dict):
                    cover = str(imgs[0].get("url") or imgs[0].get("url_size_large") or "")
                if not cover and isinstance(note.get("cover"), dict):
                    cover = str(note["cover"].get("url") or "")

                posts.append(
                    StandardizedPost(
                        id=nid,
                        title=title,
                        create_time=ctime,
                        likes=likes,
                        comments=comments,
                        collects=collects,
                        shares=shares,
                        views=None,
                        content_type=content_type,
                        cover_url=cover,
                        work_url=f"https://www.xiaohongshu.com/explore/{nid}",
                    )
                )

            has_more = ndata.get("has_more")
            next_cursor = str(notes[-1].get("cursor") or ndata.get("cursor") or "")
            if has_more is False or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor

        return FetchResult(
            observed_at=observed_at,
            account=StandardizedAccount(name=author_name, followers=followers, avatar_url=avatar_url),
            posts=posts,
        )

    def _fetch_youtube(
        self,
        client: httpx.Client,
        channel_id: str,
        max_pages: int,
        existing_name: str,
        existing_followers: int,
    ) -> FetchResult:
        observed_at = self._clock.now_shanghai_iso()
        anchor_epoch = self._clock.epoch_sec()

        # Request 1: Registered route get_channel_description
        desc_payload = self._get_json(
            client,
            "/api/v1/youtube/web_v2/get_channel_description",
            {
                "channel_id": channel_id,
                "language_code": "en-US",
                "country_code": "US",
                "need_format": "true",
            },
        )
        ddata = desc_payload.get("data") or {}
        author_name = str(ddata.get("title") or existing_name)
        followers = parse_localized_count(ddata.get("subscriber_count"), allow_none=True)
        avatar_url = ""
        avatars = ddata.get("avatar") or []
        if isinstance(avatars, list) and avatars and isinstance(avatars[-1], dict):
            avatar_url = str(avatars[-1].get("url") or "")

        # Request 2: Registered route get_channel_videos (+ continuation_token pagination)
        continuation_token: str | None = None
        raw_videos: list[dict[str, Any]] = []
        seen_vids: set[str] = set()
        cached_channel: dict[str, Any] = {}

        for page_idx in range(max(1, max_pages)):
            params: dict[str, Any] = {
                "channel_id": channel_id,
                "language_code": "en-US",
                "country_code": "US",
                "need_format": "true",
            }
            if continuation_token:
                params["continuation_token"] = continuation_token
            vlist_payload = self._get_json(
                client,
                "/api/v1/youtube/web_v2/get_channel_videos",
                params,
            )
            vdata = vlist_payload.get("data") or {}
            if page_idx == 0 and isinstance(vdata.get("channel"), dict):
                cached_channel = vdata["channel"]
                if not author_name and cached_channel.get("title"):
                    author_name = str(cached_channel["title"])
                if followers is None and cached_channel.get("subscriber_count") is not None:
                    followers = parse_localized_count(cached_channel.get("subscriber_count"), allow_none=True)

            videos = vdata.get("videos") or []
            for v in videos:
                vid = str(v.get("video_id") or v.get("id") or "").strip()
                if not vid or vid in seen_vids:
                    continue
                seen_vids.add(vid)
                raw_videos.append(v)

            next_tok = vdata.get("continuation_token") or vdata.get("next_continuation_token")
            has_more = vdata.get("has_more", bool(next_tok))
            if not has_more or not next_tok or str(next_tok) == continuation_token:
                break
            continuation_token = str(next_tok)

        if followers is None:
            followers = existing_followers

        # Request 3: Registered route get_video_info (with fallback to get_video_info_v2)
        posts: list[StandardizedPost] = []
        partial_errors: list[dict[str, Any]] = []

        for v in raw_videos:
            vid = str(v.get("video_id") or v.get("id")).strip()
            detail_data: dict[str, Any] = {}
            primary_err: TikHubCollectorError | None = None
            fallback_err: TikHubCollectorError | None = None

            try:
                info_resp = self._get_json(
                    client,
                    "/api/v1/youtube/web_v2/get_video_info",
                    {"video_id": vid, "language_code": "en-US", "need_format": "true"},
                )
                detail_data = info_resp.get("data") or {}
            except TikHubCollectorError as exc:
                primary_err = exc
                detail_data = {}

            player_resp = detail_data.get("playerResponse") or {}
            video_details = player_resp.get("videoDetails") or {}
            microformat = (player_resp.get("microformat") or {}).get("playerMicroformatRenderer") or {}
            has_primary_complete = bool(
                primary_err is None
                and (video_details or microformat or detail_data.get("view_count") is not None)
            )
            has_any_primary_data = bool(primary_err is None and len(detail_data) > 0)

            # Fallback to get_video_info_v2 when primary detail threw an error or lacks playerResponse/view fields
            has_fallback_detail = False
            if not has_primary_complete:
                try:
                    info_v2 = self._get_json(
                        client,
                        "/api/v1/youtube/web_v2/get_video_info_v2",
                        {"video_id": vid, "need_format": "true"},
                    )
                    v2_data = info_v2.get("data") or {}
                    if v2_data:
                        detail_data = {**detail_data, **v2_data}
                    player_resp = detail_data.get("playerResponse") or {}
                    video_details = player_resp.get("videoDetails") or {}
                    microformat = (player_resp.get("microformat") or {}).get("playerMicroformatRenderer") or {}
                    has_fallback_detail = True
                except TikHubCollectorError as exc:
                    fallback_err = exc

            # [P0-06]: When primary detail failed (or returned empty `{}`) AND fallback detail ALSO failed,
            # NEVER fabricate a 0-like post observation (which could overwrite/downgrade an existing boom work).
            # Record the failure in partial_errors and leave existing DB metrics untouched.
            if not has_any_primary_data and not has_fallback_detail and (primary_err is not None or fallback_err is not None):
                partial_errors.append(
                    {
                        "video_id": vid,
                        "error": f"youtube_video_detail_failed:primary={primary_err};fallback={fallback_err}",
                    }
                )
                continue

            # 1) views: int | None (preserve None when genuinely absent; never fabricate 0)
            raw_view_candidates = [
                video_details.get("viewCount"),
                microformat.get("viewCount"),
                detail_data.get("view_count"),
                v.get("view_count"),
            ]
            views: int | None = None
            for cand in raw_view_candidates:
                parsed_v = parse_localized_count(cand, allow_none=True)
                if parsed_v is not None:
                    views = parsed_v
                    break

            # 2) likes: int | None ([P0-06]: distinguish genuine 0 likes vs genuinely hidden/absent None)
            likes: int | None = None
            for lcand in (
                detail_data.get("like_count"),
                detail_data.get("like_count_text"),
                microformat.get("likeCount"),
            ):
                parsed_l = parse_localized_count(lcand, allow_none=True)
                if parsed_l is not None:
                    likes = parsed_l
                    break
            if likes is None:
                likes = _extract_youtube_initial_data_likes(detail_data.get("initialData"))
            if likes is None:
                likes = parse_localized_count(v.get("like_count"), allow_none=True)

            # 3) create_time: exact publishDate / uploadDate -> fallback relative published_time
            ctime: int | None = None
            for dcand in (
                microformat.get("publishDate"),
                microformat.get("uploadDate"),
                detail_data.get("published_at"),
                detail_data.get("publish_date"),
                detail_data.get("upload_date"),
                v.get("published_at"),
            ):
                ctime = parse_exact_publish_date(dcand)
                if ctime is not None:
                    break
            if ctime is None:
                ctime = parse_relative_published_time(v.get("published_time"), anchor_epoch)

            comments = parse_localized_count(detail_data.get("comment_count", v.get("comment_count")), allow_none=True) or 0
            title = str(video_details.get("title") or detail_data.get("title") or v.get("title") or "")

            cover = str(v.get("thumbnail") or detail_data.get("thumbnail") or "")
            if not cover:
                thumbs = v.get("thumbnails") or (video_details.get("thumbnail") or {}).get("thumbnails") or []
                if isinstance(thumbs, list) and thumbs and isinstance(thumbs[-1], dict):
                    cover = str(thumbs[-1].get("url") or "")

            work_url = str(v.get("url") or f"https://www.youtube.com/watch?v={vid}")
            if work_url.startswith("/"):
                work_url = f"https://www.youtube.com{work_url}"

            posts.append(
                StandardizedPost(
                    id=vid,
                    title=title,
                    create_time=ctime,
                    likes=None if likes is None else max(0, int(likes)),
                    comments=comments,
                    collects=0,
                    shares=0,
                    views=views,
                    content_type="视频",
                    cover_url=cover,
                    work_url=work_url,
                )
            )

        if raw_videos and not posts and partial_errors:
            raise TikHubCollectorError(str(partial_errors[0]["error"]))

        return FetchResult(
            observed_at=observed_at,
            account=StandardizedAccount(name=author_name, followers=int(followers or 0), avatar_url=avatar_url),
            posts=posts,
            partial_errors=partial_errors,
        )
