#!/usr/bin/env python3
"""Zero-dependency Local OpenCLI Sync Bridge (`scripts/opencli_sync.py`).

Bridges `jackwener/OpenCLI` (`opencli` JSON output `{ "ok": true, "data": ... }`) to Viral Radar's
Bearer-protected Machine Sync endpoints (`POST /api/v1/sync/creators`, `POST /api/v1/sync/works`,
and optional `POST /api/v1/sync/transcripts`).

Security invariants:
1. NEVER uses `shell=True`; every subprocess invocation uses argument arrays with validated creator/video IDs.
2. NEVER prints `WORKER_API_TOKEN` in plaintext across stdout, stderr, or exception messages.
3. Detects Xiaohongshu / platform login-wall & risk-control responses and aborts safely without pushing corrupted data.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable
import urllib.error
import urllib.request

SHANGHAI_OFFSET = timezone(timedelta(hours=8))

_DOUYIN_SEC_UID_RE = re.compile(r"^[A-Za-z0-9_-]{6,256}$")
_XHS_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_YOUTUBE_CHANNEL_RE = re.compile(r"^(?:@[A-Za-z0-9_.-]{2,100}|[A-Za-z0-9_-]{4,128})$")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_NUM_UNIT_RE = re.compile(r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*([kKmMbBwW万亿]?)")
_REL_TIME_EN_RE = re.compile(r"(\d+)\s*(second|minute|hour|day|week|month|year)s?\s*ago", re.IGNORECASE)
_REL_TIME_ZH_RE = re.compile(r"(\d+)\s*(秒|分钟|小时|天|周|星期|个月|月|年)前")

LOGIN_WALL_KEYWORDS: tuple[str, ...] = (
    "login",
    "not logged in",
    "未登录",
    "请登录",
    "登录过期",
    "captcha",
    "验证码",
    "滑块",
    "风控",
    "risk",
    "verify",
    "300012",
    "461",
)


class OpenCLISyncError(RuntimeError):
    """Base error for OpenCLI collection, validation, or login-wall detection."""


class OpenCLILoginWallError(OpenCLISyncError):
    """Raised when OpenCLI output indicates login wall, captcha, or risk control."""


def redact_secret(text: str, secrets: list[str]) -> str:
    out = str(text or "")
    for s in sorted({x for x in secrets if x and len(x) >= 4}, key=len, reverse=True):
        out = out.replace(s, "[REDACTED]")
    return out


def shanghai_now_iso() -> str:
    return datetime.now(SHANGHAI_OFFSET).strftime("%Y-%m-%dT%H:%M:%S.%f") + "+08:00"


def parse_count(raw: Any, *, allow_none: bool = False) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None if allow_none else 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    s = str(raw).strip()
    if not s:
        return None if allow_none else 0
    if any(k in s.lower() for k in ("no views", "暂无观看")):
        return 0
    m = _NUM_UNIT_RE.search(s)
    if not m:
        return None if allow_none else 0
    val = float(m.group(1).replace(",", ""))
    unit = m.group(2)
    mult = {
        "k": 1_000.0,
        "K": 1_000.0,
        "m": 1_000_000.0,
        "M": 1_000_000.0,
        "b": 1_000_000_000.0,
        "B": 1_000_000_000_0.0 / 10.0,
        "w": 10_000.0,
        "W": 10_000.0,
        "万": 10_000.0,
        "亿": 100_000_000.0,
    }.get(unit, 1.0)
    return max(0, int(round(val * mult)))


def parse_timestamp(raw: Any, anchor_epoch: int) -> int:
    if raw is None or isinstance(raw, bool):
        return anchor_epoch
    if isinstance(raw, (int, float)):
        v = int(raw)
        return v // 1000 if v > 10_000_000_000 else max(0, v)
    s = str(raw).strip()
    if not s:
        return anchor_epoch
    if s.isdigit():
        if len(s) == 8:
            try:
                return int(datetime.strptime(s, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                pass
        v = int(s)
        return v // 1000 if v > 10_000_000_000 else v
    iso_cand = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso_cand)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SHANGHAI_OFFSET)
        return int(dt.timestamp())
    except ValueError:
        pass

    unit_map = {
        "second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800, "month": 2592000, "year": 31536000,
        "秒": 1, "分钟": 60, "小时": 3600, "天": 86400, "周": 604800, "星期": 604800, "个月": 2592000, "月": 2592000, "年": 31536000,
    }
    m_en = _REL_TIME_EN_RE.search(s)
    if m_en:
        return max(0, anchor_epoch - int(m_en.group(1)) * unit_map[m_en.group(2).lower()])
    m_zh = _REL_TIME_ZH_RE.search(s)
    if m_zh:
        return max(0, anchor_epoch - int(m_zh.group(1)) * unit_map[m_zh.group(2)])
    return anchor_epoch


def validate_creator_identifier(platform: str, creator_id: str) -> str:
    cid = (creator_id or "").strip()
    if not cid or cid.startswith("-"):
        raise OpenCLISyncError(f"invalid_creator_id:{platform}:{creator_id!r}")
    if platform == "douyin":
        if not _DOUYIN_SEC_UID_RE.match(cid):
            raise OpenCLISyncError(f"invalid_douyin_sec_uid:{cid}")
    elif platform in ("xhs", "xiaohongshu"):
        if not _XHS_USER_ID_RE.match(cid):
            raise OpenCLISyncError(f"invalid_xhs_user_id:{cid}")
    elif platform == "youtube":
        if not _YOUTUBE_CHANNEL_RE.match(cid):
            raise OpenCLISyncError(f"invalid_youtube_channel_id:{cid}")
    else:
        raise OpenCLISyncError(f"unsupported_platform:{platform}")
    return cid


def validate_video_identifier(video_id: str) -> str:
    vid = (video_id or "").strip()
    if not vid or vid.startswith("-") or not _VIDEO_ID_RE.match(vid):
        raise OpenCLISyncError(f"invalid_video_id:{video_id!r}")
    return vid


def check_opencli_envelope(payload: Any, context: str = "") -> Any:
    """Validate OpenCLI `{ "ok": true, "data": ... }` response and detect login walls / risk control."""
    if not isinstance(payload, dict):
        raise OpenCLISyncError(f"opencli_non_object_output:{context}")

    ok = payload.get("ok")
    err_field = payload.get("error") or payload.get("message") or payload.get("msg") or ""
    code_field = str(payload.get("code") or "")
    combined_err = f"{code_field} {err_field}".lower()

    if ok is False or payload.get("error"):
        if any(kw in combined_err for kw in LOGIN_WALL_KEYWORDS):
            raise OpenCLILoginWallError(f"login_wall_or_risk_control_detected:{context}:{err_field or code_field}")
        raise OpenCLISyncError(f"opencli_command_failed:{context}:{err_field or code_field or 'ok=false'}")

    data = payload.get("data")
    if isinstance(data, dict):
        # Also inspect inner data error markers (e.g. XHS web API inner need_verify / login_required)
        if data.get("need_verify") or data.get("login_required") or data.get("is_risk"):
            raise OpenCLILoginWallError(f"login_wall_or_risk_control_in_data:{context}")
        inner_err = str(data.get("error") or data.get("err_msg") or "").lower()
        if inner_err and any(kw in inner_err for kw in LOGIN_WALL_KEYWORDS):
            raise OpenCLILoginWallError(f"login_wall_or_risk_control_in_data:{context}:{inner_err}")

    return data if "data" in payload else payload


def run_opencli_command(
    opencli_bin: str,
    subcommand_args: list[str],
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout_sec: int = 60,
) -> dict[str, Any]:
    """Execute `opencli` strictly with `shell=False` and parse JSON stdout."""
    for arg in subcommand_args:
        if "\x00" in arg:
            raise OpenCLISyncError("null_byte_in_argument")
    cmd = [opencli_bin, *subcommand_args, "--format", "json"]
    proc = runner(
        cmd,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()

    if stdout:
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                check_opencli_envelope(parsed, context=" ".join(subcommand_args[:2]))
                return parsed
        except OpenCLISyncError:
            raise
        except json.JSONDecodeError:
            pass

    combined = f"{stdout} {stderr}".lower()
    if any(kw in combined for kw in LOGIN_WALL_KEYWORDS):
        raise OpenCLILoginWallError(f"login_wall_or_risk_control_cli:{' '.join(subcommand_args[:2])}")
    if proc.returncode != 0:
        raise OpenCLISyncError(f"opencli_exit_{proc.returncode}:{stderr[:240] or stdout[:240]}")
    raise OpenCLISyncError(f"opencli_invalid_json_stdout:{stdout[:200]}")


def parse_douyin_opencli(
    sec_uid: str,
    videos_envelope: dict[str, Any],
    profile_envelope: dict[str, Any] | None = None,
    *,
    anchor_epoch: int = 1_733_700_000,
    fallback_name: str = "",
    fallback_followers: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    clean_uid = validate_creator_identifier("douyin", sec_uid)
    vdata = check_opencli_envelope(videos_envelope, context="douyin user-videos")
    pdata = check_opencli_envelope(profile_envelope, context="douyin profile") if profile_envelope else {}

    raw_items: list[dict[str, Any]] = []
    creator_meta: dict[str, Any] = {}
    if isinstance(vdata, list):
        raw_items = vdata
    elif isinstance(vdata, dict):
        raw_items = vdata.get("videos") or vdata.get("aweme_list") or vdata.get("items") or []
        creator_meta = vdata.get("user") or vdata.get("author") or vdata.get("creator") or {}

    if isinstance(pdata, dict):
        p_user = pdata.get("user") if isinstance(pdata.get("user"), dict) else pdata
        creator_meta = {**creator_meta, **p_user}

    name = str(
        creator_meta.get("nickname")
        or creator_meta.get("name")
        or fallback_name
        or clean_uid
    )
    followers = parse_count(
        creator_meta.get("follower_count", creator_meta.get("followers", creator_meta.get("fans", fallback_followers)))
    ) or 0
    avatar_url = str(creator_meta.get("avatar_url") or creator_meta.get("avatar") or "")

    posts: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        wid = str(item.get("aweme_id") or item.get("id") or item.get("video_id") or "").strip()
        if not wid:
            continue
        if name == clean_uid and isinstance(item.get("author"), dict) and item["author"].get("nickname"):
            name = str(item["author"]["nickname"])
        if followers == 0 and isinstance(item.get("author"), dict) and item["author"].get("follower_count"):
            followers = parse_count(item["author"]["follower_count"]) or 0

        stats = item.get("statistics") if isinstance(item.get("statistics"), dict) else item
        is_img = bool(item.get("images")) or str(item.get("type") or item.get("content_type") or "").lower() in ("image", "note", "图文")
        posts.append(
            {
                "id": wid,
                "title": str(item.get("desc") or item.get("title") or ""),
                "create_time": parse_timestamp(item.get("create_time") or item.get("published_at"), anchor_epoch),
                "likes": parse_count(stats.get("digg_count", stats.get("likes", 0))) or 0,
                "comments": parse_count(stats.get("comment_count", stats.get("comments", 0))) or 0,
                "collects": parse_count(stats.get("collect_count", stats.get("collects", 0))) or 0,
                "shares": parse_count(stats.get("share_count", stats.get("shares", 0))) or 0,
                "views": None,
                "content_type": "图文" if is_img else "视频",
                "cover_url": str(item.get("cover_url") or item.get("cover") or ""),
                "work_url": str(item.get("url") or item.get("share_url") or f"https://www.douyin.com/video/{wid}"),
            }
        )

    creator_obj = {
        "platform": "douyin",
        "platform_id": clean_uid,
        "name": name,
        "followers": followers,
        "avatar_url": avatar_url,
        "profile_url": f"https://www.douyin.com/user/{clean_uid}",
    }
    return creator_obj, posts


def parse_xhs_opencli(
    user_id: str,
    user_envelope: dict[str, Any],
    *,
    anchor_epoch: int = 1_733_700_000,
    fallback_name: str = "",
    fallback_followers: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    clean_uid = validate_creator_identifier("xhs", user_id)
    udata = check_opencli_envelope(user_envelope, context="xiaohongshu user")

    raw_notes: list[dict[str, Any]] = []
    user_meta: dict[str, Any] = {}
    if isinstance(udata, list):
        raw_notes = udata
    elif isinstance(udata, dict):
        user_meta = udata.get("user") or udata.get("profile") or udata
        raw_notes = udata.get("notes") or udata.get("posts") or udata.get("items") or []

    name = str(user_meta.get("nickname") or user_meta.get("name") or fallback_name or clean_uid)
    followers = parse_count(
        user_meta.get("fans", user_meta.get("followers", user_meta.get("follower_count", fallback_followers)))
    ) or 0
    avatar_url = str(user_meta.get("avatar") or user_meta.get("images") or "")

    posts: list[dict[str, Any]] = []
    for note in raw_notes:
        if not isinstance(note, dict):
            continue
        nid = str(note.get("note_id") or note.get("id") or "").strip()
        if not nid:
            continue
        ntype = str(note.get("type") or note.get("content_type") or "normal").lower()
        is_video = ntype in ("video", "视频")
        posts.append(
            {
                "id": nid,
                "title": str(note.get("display_title") or note.get("title") or note.get("desc") or ""),
                "create_time": parse_timestamp(note.get("time") or note.get("create_time") or note.get("published_at"), anchor_epoch),
                "likes": parse_count(note.get("likes", note.get("liked_count", 0))) or 0,
                "comments": parse_count(note.get("comments", note.get("comments_count", 0))) or 0,
                "collects": parse_count(note.get("collects", note.get("collected_count", 0))) or 0,
                "shares": parse_count(note.get("shares", note.get("shared_count", 0))) or 0,
                "views": None,
                "content_type": "视频" if is_video else "图文",
                "cover_url": str(note.get("cover_url") or note.get("cover") or ""),
                "work_url": str(note.get("url") or f"https://www.xiaohongshu.com/explore/{nid}"),
            }
        )

    creator_obj = {
        "platform": "xhs",
        "platform_id": clean_uid,
        "name": name,
        "followers": followers,
        "avatar_url": avatar_url,
        "profile_url": f"https://www.xiaohongshu.com/user/profile/{clean_uid}",
    }
    return creator_obj, posts


def parse_youtube_opencli(
    channel_id: str,
    channel_envelope: dict[str, Any],
    video_details_by_id: dict[str, dict[str, Any]] | None = None,
    transcripts_by_id: dict[str, dict[str, Any]] | None = None,
    *,
    anchor_epoch: int = 1_733_700_000,
    fallback_name: str = "",
    fallback_followers: int = 0,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    clean_cid = validate_creator_identifier("youtube", channel_id)
    cdata = check_opencli_envelope(channel_envelope, context="youtube channel")

    raw_videos: list[dict[str, Any]] = []
    chan_meta: dict[str, Any] = {}
    if isinstance(cdata, list):
        raw_videos = cdata
    elif isinstance(cdata, dict):
        chan_meta = cdata.get("channel") if isinstance(cdata.get("channel"), dict) else cdata
        raw_videos = cdata.get("videos") or cdata.get("items") or []

    name = str(chan_meta.get("title") or chan_meta.get("name") or fallback_name or clean_cid)
    followers = parse_count(
        chan_meta.get("subscriber_count", chan_meta.get("subscribers", chan_meta.get("followers", fallback_followers)))
    ) or 0
    avatar_url = str(chan_meta.get("avatar_url") or chan_meta.get("avatar") or "")

    posts: list[dict[str, Any]] = []
    synced_transcripts: list[dict[str, Any]] = []

    for v in raw_videos:
        if not isinstance(v, dict):
            continue
        raw_vid = str(v.get("video_id") or v.get("id") or "").strip()
        if not raw_vid:
            continue
        vid = validate_video_identifier(raw_vid)

        detail: dict[str, Any] = {}
        if video_details_by_id and vid in video_details_by_id:
            d_raw = check_opencli_envelope(video_details_by_id[vid], context=f"youtube video {vid}")
            if isinstance(d_raw, dict):
                detail = d_raw

        views = parse_count(
            detail.get("view_count", detail.get("views", v.get("view_count", v.get("views")))),
            allow_none=True,
        )
        likes = parse_count(
            detail.get("like_count", detail.get("likes", v.get("like_count", v.get("likes", 0))))
        ) or 0
        comments = parse_count(
            detail.get("comment_count", detail.get("comments", v.get("comment_count", v.get("comments", 0))))
        ) or 0
        ctime = parse_timestamp(
            detail.get("published_at")
            or detail.get("upload_date")
            or detail.get("publish_date")
            or v.get("published_at")
            or v.get("published_time")
            or v.get("create_time"),
            anchor_epoch,
        )

        tr_text: str | None = None
        if transcripts_by_id and vid in transcripts_by_id:
            tr_raw = check_opencli_envelope(transcripts_by_id[vid], context=f"youtube transcript {vid}")
            if isinstance(tr_raw, str):
                tr_text = tr_raw.strip()
            elif isinstance(tr_raw, list):
                tr_text = "\n".join(
                    str(seg.get("text") if isinstance(seg, dict) else seg).strip()
                    for seg in tr_raw
                    if (seg.get("text") if isinstance(seg, dict) else seg)
                ).strip()
            elif isinstance(tr_raw, dict):
                if isinstance(tr_raw.get("text"), str):
                    tr_text = tr_raw["text"].strip()
                elif isinstance(tr_raw.get("segments"), list):
                    tr_text = "\n".join(
                        str(seg.get("text") or "").strip()
                        for seg in tr_raw["segments"]
                        if isinstance(seg, dict) and seg.get("text")
                    ).strip()
            if tr_text:
                synced_transcripts.append(
                    {
                        "platform": "youtube",
                        "platform_work_id": vid,
                        "content": tr_text,
                        "language": "zh",
                        "source": "whisper",
                        "is_demo": False,
                    }
                )

        post_entry: dict[str, Any] = {
            "id": vid,
            "title": str(detail.get("title") or v.get("title") or ""),
            "create_time": ctime,
            "likes": likes,
            "comments": comments,
            "collects": 0,
            "shares": 0,
            "views": views,
            "content_type": "视频",
            "cover_url": str(detail.get("thumbnail") or v.get("thumbnail") or v.get("cover_url") or ""),
            "work_url": str(detail.get("url") or v.get("url") or f"https://www.youtube.com/watch?v={vid}"),
        }
        if tr_text:
            post_entry["transcript"] = tr_text
        posts.append(post_entry)

    creator_obj = {
        "platform": "youtube",
        "platform_id": clean_cid,
        "name": name,
        "followers": followers,
        "avatar_url": avatar_url,
        "profile_url": f"https://www.youtube.com/channel/{clean_cid}" if not clean_cid.startswith("@") else f"https://www.youtube.com/{clean_cid}",
    }
    return creator_obj, posts, synced_transcripts


def compute_default_batch_id(creators_payload: list[dict[str, Any]], works_creators: list[dict[str, Any]]) -> str:
    canonical = json.dumps({"c": creators_payload, "w": works_creators}, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"opencli_{digest}"


def post_sync_json(url: str, token: str, payload: dict[str, Any], timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ViralRadar-OpenCLISync/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {"detail": raw}
        except Exception:
            parsed = {"detail": raw}
        return exc.code, parsed


def _resolve_token(token_arg: str) -> str:
    if token_arg.startswith("env:"):
        return os.environ.get(token_arg[4:], "").strip()
    if token_arg:
        return token_arg.strip()
    return os.environ.get("WORKER_API_TOKEN", "").strip()


def build_sync_bundle_from_fixture(
    fixture_data: dict[str, Any],
    *,
    observed_at: str,
    batch_id: str | None = None,
    anchor_epoch: int = 1_733_700_000,
) -> dict[str, Any]:
    """Build standardized `/api/v1/sync/*` payloads from an offline OpenCLI fixture file.
    Supports either:
    - Multi-creator bundle: `{"creators": [{"platform": "douyin"|"xhs"|"youtube", "creator_id": "...", "response": {...}, "profile_response": {...}, "video_details": {...}, "transcripts": {...}}]}`
    - Single creator envelope: `{"platform": "...", "creator_id": "...", "response": {...}}`
    """
    entries: list[dict[str, Any]] = []
    if isinstance(fixture_data.get("creators"), list):
        entries = fixture_data["creators"]
    elif fixture_data.get("platform") and fixture_data.get("creator_id"):
        entries = [fixture_data]
    else:
        raise OpenCLISyncError("invalid_fixture_structure:expected_creators_list_or_platform_creator_id")

    creators_items: list[dict[str, Any]] = []
    works_creators: list[dict[str, Any]] = []
    transcript_items: list[dict[str, Any]] = []

    for entry in entries:
        plat_raw = str(entry.get("platform") or "").strip().lower()
        plat = "xhs" if plat_raw == "xiaohongshu" else plat_raw
        cid = str(entry.get("creator_id") or entry.get("platform_id") or "").strip()
        resp_env = entry.get("response") if isinstance(entry.get("response"), dict) else entry
        fb_name = str(entry.get("name") or "")
        fb_followers = int(entry.get("followers") or 0)

        if plat == "douyin":
            c_obj, posts = parse_douyin_opencli(
                cid,
                resp_env,
                entry.get("profile_response"),
                anchor_epoch=anchor_epoch,
                fallback_name=fb_name,
                fallback_followers=fb_followers,
            )
        elif plat == "xhs":
            c_obj, posts = parse_xhs_opencli(
                cid,
                resp_env,
                anchor_epoch=anchor_epoch,
                fallback_name=fb_name,
                fallback_followers=fb_followers,
            )
        elif plat == "youtube":
            c_obj, posts, trs = parse_youtube_opencli(
                cid,
                resp_env,
                entry.get("video_details"),
                entry.get("transcripts"),
                anchor_epoch=anchor_epoch,
                fallback_name=fb_name,
                fallback_followers=fb_followers,
            )
            transcript_items.extend(trs)
        else:
            raise OpenCLISyncError(f"unsupported_platform:{plat}")

        creators_items.append(c_obj)
        works_creators.append({**c_obj, "posts": posts})

    eff_batch_id = batch_id or compute_default_batch_id(creators_items, works_creators)
    return {
        "batch_id": eff_batch_id,
        "observed_at": observed_at,
        "creators_payload": {
            "batch_id": eff_batch_id,
            "observed_at": observed_at,
            "is_demo": False,
            "items": creators_items,
        },
        "works_payload": {
            "batch_id": eff_batch_id,
            "observed_at": observed_at,
            "is_demo": False,
            "creators": works_creators,
        },
        "transcripts_payload": {"items": transcript_items} if transcript_items else None,
    }


def collect_live_opencli_bundle(
    targets: list[dict[str, Any]],
    *,
    opencli_bin: str,
    fetch_profile: bool,
    fetch_video_details: bool,
    fetch_transcript: bool,
    observed_at: str,
    batch_id: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, Any]:
    anchor_epoch = int(datetime.now(timezone.utc).timestamp())
    synthetic_entries: list[dict[str, Any]] = []

    for tgt in targets:
        plat_raw = str(tgt.get("platform") or "").strip().lower()
        plat = "xhs" if plat_raw == "xiaohongshu" else plat_raw
        cid = validate_creator_identifier(plat, str(tgt.get("creator_id") or tgt.get("platform_id") or ""))

        if plat == "douyin":
            v_env = run_opencli_command(opencli_bin, ["douyin", "user-videos", cid], runner=runner)
            p_env = (
                run_opencli_command(opencli_bin, ["douyin", "profile", cid], runner=runner)
                if fetch_profile
                else None
            )
            synthetic_entries.append(
                {
                    "platform": "douyin",
                    "creator_id": cid,
                    "name": tgt.get("name", ""),
                    "followers": tgt.get("followers", 0),
                    "response": v_env,
                    "profile_response": p_env,
                }
            )
        elif plat == "xhs":
            u_env = run_opencli_command(opencli_bin, ["xiaohongshu", "user", cid], runner=runner)
            synthetic_entries.append(
                {
                    "platform": "xhs",
                    "creator_id": cid,
                    "name": tgt.get("name", ""),
                    "followers": tgt.get("followers", 0),
                    "response": u_env,
                }
            )
        elif plat == "youtube":
            c_env = run_opencli_command(opencli_bin, ["youtube", "channel", cid], runner=runner)
            cdata = c_env.get("data") if isinstance(c_env.get("data"), dict) else {}
            vlist = cdata.get("videos") if isinstance(cdata, dict) else (c_env.get("data") if isinstance(c_env.get("data"), list) else [])
            v_details: dict[str, Any] = {}
            v_trs: dict[str, Any] = {}
            if isinstance(vlist, list):
                for v in vlist:
                    if not isinstance(v, dict):
                        continue
                    raw_vid = str(v.get("video_id") or v.get("id") or "").strip()
                    if not raw_vid:
                        continue
                    vid = validate_video_identifier(raw_vid)
                    if fetch_video_details:
                        v_details[vid] = run_opencli_command(opencli_bin, ["youtube", "video", vid], runner=runner)
                    if fetch_transcript:
                        try:
                            v_trs[vid] = run_opencli_command(opencli_bin, ["youtube", "transcript", vid], runner=runner)
                        except OpenCLISyncError:
                            # Subtitles may legitimately not exist on some videos
                            pass
            synthetic_entries.append(
                {
                    "platform": "youtube",
                    "creator_id": cid,
                    "name": tgt.get("name", ""),
                    "followers": tgt.get("followers", 0),
                    "response": c_env,
                    "video_details": v_details,
                    "transcripts": v_trs,
                }
            )

    return build_sync_bundle_from_fixture(
        {"creators": synthetic_entries},
        observed_at=observed_at,
        batch_id=batch_id,
        anchor_epoch=anchor_epoch,
    )


def main(
    argv: list[str] | None = None,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    parser = argparse.ArgumentParser(description="Viral Radar Local OpenCLI Sync Bridge")
    parser.add_argument("--config", help="Path to creators.json config file")
    parser.add_argument("--platform", choices=["douyin", "xhs", "xiaohongshu", "youtube"], help="Single creator platform")
    parser.add_argument("--creator-id", help="Single creator platform ID (sec_uid / user_id / channel_id)")
    parser.add_argument("--name", default="", help="Optional creator fallback name")
    parser.add_argument("--followers", type=int, default=0, help="Optional creator fallback follower count")
    parser.add_argument("--fixture", help="Offline OpenCLI JSON fixture path (no Chrome/opencli required)")
    parser.add_argument("--opencli-bin", default=os.environ.get("OPENCLI_BIN", "opencli"))
    parser.add_argument("--fetch-profile", action="store_true", help="Fetch douyin profile for follower counts")
    parser.add_argument("--fetch-video-details", action="store_true", help="Fetch youtube per-video details")
    parser.add_argument("--fetch-transcript", action="store_true", help="Fetch youtube transcripts/subtitles")
    parser.add_argument("--server", default=os.environ.get("VIRAL_RADAR_SERVER", "http://127.0.0.1:8000"))
    parser.add_argument("--token", default="env:WORKER_API_TOKEN", help="Bearer token or env:WORKER_API_TOKEN")
    parser.add_argument("--batch-id", default=None, help="Optional idempotent batch_id")
    parser.add_argument("--observed-at", default=None, help="Optional ISO-8601 observation timestamp")
    parser.add_argument("--dry-run", action="store_true", help="Print standardized Sync Payload JSON without sending HTTP requests")
    args = parser.parse_args(argv)

    token = _resolve_token(args.token)
    secrets_list = [token, os.environ.get("WORKER_API_TOKEN", "")]
    obs_at = args.observed_at or shanghai_now_iso()

    try:
        if args.fixture:
            fixture_raw = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
            bundle = build_sync_bundle_from_fixture(
                fixture_raw,
                observed_at=obs_at,
                batch_id=args.batch_id,
            )
        else:
            targets: list[dict[str, Any]] = []
            if args.config:
                cfg_data = json.loads(Path(args.config).read_text(encoding="utf-8"))
                targets.extend(cfg_data if isinstance(cfg_data, list) else (cfg_data.get("creators") or []))
            if args.platform and args.creator_id:
                targets.append(
                    {
                        "platform": args.platform,
                        "creator_id": args.creator_id,
                        "name": args.name,
                        "followers": args.followers,
                    }
                )
            if not targets:
                sys.stderr.write("ERROR: specify --fixture, --config <creators.json>, or --platform + --creator-id.\n")
                return 2

            bundle = collect_live_opencli_bundle(
                targets,
                opencli_bin=args.opencli_bin,
                fetch_profile=args.fetch_profile,
                fetch_video_details=args.fetch_video_details,
                fetch_transcript=args.fetch_transcript,
                observed_at=obs_at,
                batch_id=args.batch_id,
                runner=runner,
            )

        if args.dry_run:
            print(redact_secret(json.dumps(bundle, ensure_ascii=False, indent=2), secrets_list))
            return 0

        if not token:
            sys.stderr.write("ERROR: WORKER_API_TOKEN is required when not running with --dry-run.\n")
            return 2

        base = args.server.rstrip("/")
        c_code, c_resp = post_sync_json(f"{base}/api/v1/sync/creators", token, bundle["creators_payload"])
        if c_code != 200:
            sys.stderr.write(
                redact_secret(f"ERROR: /api/v1/sync/creators HTTP {c_code}: {c_resp}\n", secrets_list)
            )
            return 1

        w_code, w_resp = post_sync_json(f"{base}/api/v1/sync/works", token, bundle["works_payload"])
        if w_code != 200:
            sys.stderr.write(
                redact_secret(f"ERROR: /api/v1/sync/works HTTP {w_code}: {w_resp}\n", secrets_list)
            )
            return 1

        tr_resp = None
        if bundle.get("transcripts_payload"):
            t_code, tr_resp = post_sync_json(f"{base}/api/v1/sync/transcripts", token, bundle["transcripts_payload"])
            if t_code != 200:
                sys.stderr.write(
                    redact_secret(f"ERROR: /api/v1/sync/transcripts HTTP {t_code}: {tr_resp}\n", secrets_list)
                )
                return 1

        summary = {
            "status": "synced",
            "batch_id": bundle["batch_id"],
            "creators_sync": c_resp,
            "works_sync": w_resp,
            "transcripts_sync": tr_resp,
        }
        print(redact_secret(json.dumps(summary, ensure_ascii=False), secrets_list))
        return 0

    except OpenCLILoginWallError as exc:
        sys.stderr.write(redact_secret(f"LOGIN_WALL_ABORT: {exc}\n", secrets_list))
        return 3
    except OpenCLISyncError as exc:
        sys.stderr.write(redact_secret(f"OPENCLI_SYNC_ERROR: {exc}\n", secrets_list))
        return 1
    except Exception as exc:
        sys.stderr.write(redact_secret(f"UNEXPECTED_ERROR: {type(exc).__name__}: {exc}\n", secrets_list))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
