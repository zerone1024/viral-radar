#!/usr/bin/env python3
"""Zero-dependency Local OpenCLI Sync Bridge (`scripts/opencli_sync.py`).

Bridges `jackwener/OpenCLI` (verified against upstream commit `5ee6512a74cb67cad88e2e5f41c31dac0e22effa`,
`opencli ... --format json` -> `{ "ok": true, "data": ... }`) to Viral Radar's Bearer-protected
Machine Sync endpoints (`POST /api/v1/sync/creators`, `POST /api/v1/sync/works`, and optional
`POST /api/v1/sync/transcripts`).

Security & Data Integrity Invariants:
1. NEVER uses `shell=True`; every subprocess invocation uses argument arrays with validated creator/video IDs.
2. NEVER prints `WORKER_API_TOKEN` in plaintext across stdout, stderr, state files, or exception messages.
3. Detects platform login-wall / captcha / risk-control responses (`AUTH_REQUIRED`, `LOGIN_WALL`, `300012`, etc.)
   and aborts safely with exit code 3 without pushing corrupted data.
4. Parses authentic upstream `jackwener/OpenCLI@5ee6512a` wire shapes (`youtube channel`/`video` `field/value` rows,
   `youtube transcript` segments, `douyin user-videos` + arg-free `douyin profile` with identity matching,
   `xiaohongshu user` notes), distinguishing unknown (`None`) from genuine zero (`0`).
5. Assigns a stable, reusable `(batch_id, observed_at)` session identity with per-stage completion tracking
   (`creators`, `works`, `transcripts`) across retries via `--state-file`.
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
import urllib.parse
import urllib.request

UPSTREAM_OPENCLI_COMMIT = "5ee6512a74cb67cad88e2e5f41c31dac0e22effa"
SHANGHAI_OFFSET = timezone(timedelta(hours=8))

_DOUYIN_SEC_UID_RE = re.compile(r"^MS4wLjABAAAA[A-Za-z0-9_-]{8,256}$")
_XHS_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_YOUTUBE_CHANNEL_RE = re.compile(r"^(?:@[A-Za-z0-9_.-]{2,100}|[A-Za-z0-9_-]{4,128})$")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_NUM_UNIT_RE = re.compile(r"([0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|[0-9]+(?:\.[0-9]+)?)\s*([kKmMbBwW万亿]?)")
_REL_TIME_EN_RE = re.compile(r"(\d+)\s*(second|minute|hour|day|week|month|year)s?\s*ago", re.IGNORECASE)
_REL_TIME_ZH_RE = re.compile(r"(\d+)\s*(秒|分钟|小时|天|周|星期|个月|月|年)前")

LOGIN_WALL_CODES: frozenset[str] = frozenset(
    {
        "AUTH_REQUIRED",
        "LOGIN_WALL",
        "LOGIN_REQUIRED",
        "CAPTCHA_REQUIRED",
        "RISK_CONTROL",
        "300012",
        "461",
    }
)

LOGIN_WALL_KEYWORDS: tuple[str, ...] = (
    "auth_required",
    "login_wall",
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
    """Base error for OpenCLI collection, validation, or unrecognized payload shape."""


class OpenCLILoginWallError(OpenCLISyncError):
    """Raised when OpenCLI output indicates login wall, auth required, captcha, or risk control."""


class OpenCLIEmptyResultError(OpenCLISyncError):
    """Raised when OpenCLI returns `error.code == 'EMPTY_RESULT'` (e.g. YouTube video without subtitles)."""


def redact_secret(text: str, secrets: list[str]) -> str:
    out = str(text or "")
    for s in sorted({x for x in secrets if x and len(x) >= 4}, key=len, reverse=True):
        out = out.replace(s, "[REDACTED]")
    return out


def shanghai_now_iso() -> str:
    return datetime.now(SHANGHAI_OFFSET).strftime("%Y-%m-%dT%H:%M:%S.%f") + "+08:00"


def normalize_iso_shanghai(raw_obs: str | None) -> str:
    if not raw_obs or not str(raw_obs).strip():
        return shanghai_now_iso()
    s = str(raw_obs).strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise OpenCLISyncError(f"invalid_observed_at:{raw_obs}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_OFFSET)
    else:
        dt = dt.astimezone(SHANGHAI_OFFSET)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f") + "+08:00"


def anchor_epoch_from_observed_at(observed_at: str) -> int:
    norm = normalize_iso_shanghai(observed_at)
    return max(0, int(datetime.fromisoformat(norm).timestamp()))


def parse_count(raw: Any, *, allow_none: bool = False) -> int | None:
    """Parse localized count strings ('28K subscribers', '2.0万', '26,500 views', '0', 'No views')
    while preserving `None` for empty/missing strings when `allow_none=True` ([P0-05]).
    """
    if raw is None or isinstance(raw, bool):
        return None if allow_none else 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    s = str(raw).strip()
    if not s or s in ("-", "N/A", "null", "None", "unknown"):
        return None if allow_none else 0
    low = s.lower()
    if any(k in low for k in ("no views", "no likes", "no subscribers", "暂无观看", "无观看", "暂无点赞")):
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
        "B": 1_000_000_000.0,
        "w": 10_000.0,
        "W": 10_000.0,
        "万": 10_000.0,
        "亿": 100_000_000.0,
    }.get(unit, 1.0)
    return max(0, int(round(val * mult)))


def parse_optional_timestamp(raw: Any, anchor_epoch: int) -> int | None:
    """Parse exact ISO/YYYY-MM-DD/epoch or relative ('2 days ago', '3天前') timestamp.
    Returns `None` when absent/unparseable rather than fabricating fluctuating wall-clock time ([P0-05], [P0-07]).
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        v = int(raw)
        if v <= 0:
            return None
        return v // 1000 if v > 10_000_000_000 else v
    s = str(raw).strip()
    if not s:
        return None
    if s.isdigit():
        if len(s) == 8:
            try:
                return int(datetime.strptime(s, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                pass
        v = int(s)
        if v <= 0:
            return None
        return v // 1000 if v > 10_000_000_000 else v
    if any(k in s.lower() for k in ("just now", "刚刚")):
        return anchor_epoch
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
    return None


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


def extract_youtube_video_id_from_url(raw_url: str) -> str | None:
    s = (raw_url or "").strip()
    if not s:
        return None
    try:
        parsed = urllib.parse.urlparse(s)
    except Exception:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if host == "youtu.be" or host.endswith(".youtu.be"):
        cand = parsed.path.strip("/").split("/")[0]
        return validate_video_identifier(cand) if cand else None
    if host == "youtube.com" or host.endswith(".youtube.com"):
        qs = urllib.parse.parse_qs(parsed.query)
        if qs.get("v") and qs["v"][0].strip():
            return validate_video_identifier(qs["v"][0].strip())
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
            return validate_video_identifier(parts[1])
    return None


def check_opencli_envelope(payload: Any, context: str = "") -> Any:
    """Validate OpenCLI `{ "ok": true, "data": ... }` envelope and classify errors (`5ee6512a`)."""
    if not isinstance(payload, dict):
        raise OpenCLISyncError(f"opencli_non_object_output:{context}")

    ok = payload.get("ok")
    err_raw = payload.get("error")
    err_code = str(payload.get("code") or "")
    err_msg = str(payload.get("message") or payload.get("msg") or "")

    if isinstance(err_raw, dict):
        err_code = str(err_raw.get("code") or err_code)
        err_msg = str(err_raw.get("message") or err_msg or err_raw)
    elif err_raw is not None:
        err_msg = str(err_raw)

    if ok is False or err_raw:
        upper_code = err_code.strip().upper()
        if upper_code == "EMPTY_RESULT":
            raise OpenCLIEmptyResultError(f"opencli_empty_result:{context}:{err_msg or upper_code}")
        combined_err = f"{err_code} {err_msg}".lower()
        if upper_code in LOGIN_WALL_CODES or any(kw in combined_err for kw in LOGIN_WALL_KEYWORDS):
            raise OpenCLILoginWallError(f"login_wall_or_risk_control_detected:{context}:{err_code}:{err_msg}")
        raise OpenCLISyncError(f"opencli_command_failed:{context}:{err_code or err_msg or 'ok=false'}")

    if "data" not in payload:
        raise OpenCLISyncError(f"opencli_missing_data_field:{context}")

    data = payload.get("data")
    if isinstance(data, dict):
        if data.get("need_verify") or data.get("login_required") or data.get("is_risk"):
            raise OpenCLILoginWallError(f"login_wall_or_risk_control_in_data:{context}")
        inner_err = str(data.get("error") or data.get("err_msg") or "").lower()
        if inner_err and any(kw in inner_err for kw in LOGIN_WALL_KEYWORDS):
            raise OpenCLILoginWallError(f"login_wall_or_risk_control_in_data:{context}:{inner_err}")

    return data


def run_opencli_command(
    opencli_bin: str,
    subcommand_args: list[str],
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout_sec: int = 60,
) -> dict[str, Any]:
    """Execute `opencli <site> <cmd> ... --format json` strictly with `shell=False`."""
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


def _match_douyin_profile_identity(
    profile_row: dict[str, Any],
    *,
    clean_sec_uid: str,
    expected_uid: str = "",
    fallback_name: str = "",
) -> bool:
    """[P0-05] & [R2-P1-01]: `opencli douyin profile` has NO target argument and returns the logged-in user's own profile.
    Merge profile metadata ONLY when verifiable platform IDs (`sec_uid` or `uid`) match and NEVER on display nickname
    (since distinct Douyin accounts can share the same nickname).
    """
    _ = fallback_name  # Display nickname is non-unique and never used for identity binding
    p_sec = str(profile_row.get("sec_uid") or profile_row.get("sec_user_id") or "").strip()
    p_uid = str(profile_row.get("uid") or "").strip()
    exp_uid = str(expected_uid or "").strip()

    # Explicit conflict on either verifiable identifier immediately disqualifies profile merge
    if p_sec and clean_sec_uid and p_sec != clean_sec_uid:
        return False
    if exp_uid and p_uid and p_uid != exp_uid:
        return False

    if p_sec and p_sec == clean_sec_uid:
        return True
    if exp_uid and p_uid and p_uid == exp_uid:
        return True
    return False


def parse_douyin_opencli(
    sec_uid: str,
    videos_envelope: dict[str, Any],
    profile_envelope: dict[str, Any] | None = None,
    *,
    anchor_epoch: int,
    fallback_name: str = "",
    fallback_followers: int | None = None,
    expected_uid: str = "",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse `opencli douyin user-videos <sec_uid>` + optional `opencli douyin profile` (`5ee6512a`)."""
    clean_uid = validate_creator_identifier("douyin", sec_uid)
    vdata = check_opencli_envelope(videos_envelope, context="douyin user-videos")

    raw_items: list[Any]
    creator_meta: dict[str, Any] = {}
    if isinstance(vdata, list):
        raw_items = vdata
    elif isinstance(vdata, dict):
        if not any(k in vdata for k in ("videos", "aweme_list", "items")):
            if vdata:
                raise OpenCLISyncError("unrecognized_douyin_user_videos_object")
            raw_items = []
        else:
            raw_items = vdata.get("videos") or vdata.get("aweme_list") or vdata.get("items") or []
            if not isinstance(raw_items, list):
                raise OpenCLISyncError("unrecognized_douyin_user_videos_items_type")
            creator_meta = vdata.get("user") or vdata.get("author") or vdata.get("creator") or {}
    else:
        raise OpenCLISyncError(f"unrecognized_douyin_user_videos_data_type:{type(vdata).__name__}")

    matched_profile: dict[str, Any] = {}
    if profile_envelope is not None:
        pdata = check_opencli_envelope(profile_envelope, context="douyin profile")
        cand_profiles: list[dict[str, Any]] = []
        if isinstance(pdata, list):
            for p in pdata:
                if not isinstance(p, dict) or not any(k in p for k in ("uid", "nickname", "follower_count", "sec_uid")):
                    raise OpenCLISyncError("unrecognized_douyin_profile_row")
                cand_profiles.append(p)
        elif isinstance(pdata, dict):
            p_inner = pdata.get("user") if isinstance(pdata.get("user"), dict) else pdata
            if p_inner and not any(k in p_inner for k in ("uid", "nickname", "follower_count", "followers", "fans", "sec_uid")):
                raise OpenCLISyncError("unrecognized_douyin_profile_object")
            if p_inner:
                cand_profiles.append(p_inner)
        else:
            raise OpenCLISyncError(f"unrecognized_douyin_profile_data_type:{type(pdata).__name__}")

        for p_row in cand_profiles:
            if _match_douyin_profile_identity(
                p_row,
                clean_sec_uid=clean_uid,
                expected_uid=expected_uid,
                fallback_name=fallback_name,
            ):
                matched_profile = p_row
                break

    merged_meta = {**creator_meta, **matched_profile}
    name = str(
        merged_meta.get("nickname")
        or merged_meta.get("name")
        or fallback_name
        or clean_uid
    )

    raw_f = merged_meta.get("follower_count", merged_meta.get("followers", merged_meta.get("fans")))
    followers = parse_count(raw_f, allow_none=True)
    if followers is None and fallback_followers is not None:
        followers = max(0, int(fallback_followers))

    avatar_url = str(merged_meta.get("avatar_url") or merged_meta.get("avatar") or "")

    posts: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise OpenCLISyncError("unrecognized_douyin_video_item_non_dict")
        wid = str(item.get("aweme_id") or item.get("id") or item.get("video_id") or "").strip()
        if not wid:
            raise OpenCLISyncError("unrecognized_douyin_video_item_missing_aweme_id")

        if name == clean_uid and isinstance(item.get("author"), dict) and item["author"].get("nickname"):
            name = str(item["author"]["nickname"])
        if followers is None and isinstance(item.get("author"), dict) and item["author"].get("follower_count") is not None:
            followers = parse_count(item["author"]["follower_count"], allow_none=True)

        stats = item.get("statistics") if isinstance(item.get("statistics"), dict) else item
        is_img = bool(item.get("images")) or str(item.get("type") or item.get("content_type") or "").lower() in ("image", "note", "图文")
        ctime = parse_optional_timestamp(item.get("create_time") or item.get("published_at"), anchor_epoch)
        likes = parse_count(stats.get("digg_count", stats.get("likes")), allow_none=True)
        raw_work_url = str(item.get("url") or item.get("share_url") or "").strip()
        if not raw_work_url:
            raw_work_url = f"https://www.douyin.com/video/{wid}"

        posts.append(
            {
                "id": wid,
                "title": str(item.get("title") or item.get("desc") or ""),
                "create_time": ctime,
                "likes": 0 if likes is None else likes,
                "comments": parse_count(stats.get("comment_count", stats.get("comments", 0))) or 0,
                "collects": parse_count(stats.get("collect_count", stats.get("collects", 0))) or 0,
                "shares": parse_count(stats.get("share_count", stats.get("shares", 0))) or 0,
                "views": None,
                "content_type": "图文" if is_img else "视频",
                "cover_url": str(item.get("cover_url") or item.get("cover") or ""),
                "work_url": raw_work_url,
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
    anchor_epoch: int,
    fallback_name: str = "",
    fallback_followers: int | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse `opencli xiaohongshu user <user_id>` (`5ee6512a`: list of `{id, title, type, likes, cover, url}`)."""
    clean_uid = validate_creator_identifier("xhs", user_id)
    udata = check_opencli_envelope(user_envelope, context="xiaohongshu user")

    raw_notes: list[Any]
    user_meta: dict[str, Any] = {}
    if isinstance(udata, list):
        raw_notes = udata
    elif isinstance(udata, dict):
        if not any(k in udata for k in ("notes", "posts", "items", "user", "profile")):
            if udata:
                raise OpenCLISyncError("unrecognized_xhs_user_object")
            raw_notes = []
        else:
            user_meta = udata.get("user") or udata.get("profile") or {}
            raw_notes = udata.get("notes") or udata.get("posts") or udata.get("items") or []
            if not isinstance(raw_notes, list):
                raise OpenCLISyncError("unrecognized_xhs_notes_type")
    else:
        raise OpenCLISyncError(f"unrecognized_xhs_user_data_type:{type(udata).__name__}")

    name = str(user_meta.get("nickname") or user_meta.get("name") or fallback_name or clean_uid)
    raw_f = user_meta.get("fans", user_meta.get("followers", user_meta.get("follower_count")))
    followers = parse_count(raw_f, allow_none=True)
    if followers is None and fallback_followers is not None:
        followers = max(0, int(fallback_followers))
    avatar_url = str(user_meta.get("avatar") or user_meta.get("images") or "")

    posts: list[dict[str, Any]] = []
    for note in raw_notes:
        if not isinstance(note, dict):
            raise OpenCLISyncError("unrecognized_xhs_note_non_dict")
        nid = str(note.get("id") or note.get("note_id") or "").strip()
        if not nid:
            raise OpenCLISyncError("unrecognized_xhs_note_missing_id")
        ntype = str(note.get("type") or note.get("content_type") or "normal").lower()
        is_video = ntype in ("video", "视频")
        ctime = parse_optional_timestamp(note.get("time") or note.get("create_time") or note.get("published_at"), anchor_epoch)
        likes = parse_count(note.get("likes", note.get("liked_count")), allow_none=True)
        raw_url = str(note.get("url") or "").strip() or f"https://www.xiaohongshu.com/explore/{nid}"

        posts.append(
            {
                "id": nid,
                "title": str(note.get("title") or note.get("display_title") or note.get("desc") or ""),
                "create_time": ctime,
                "likes": 0 if likes is None else likes,
                "comments": parse_count(note.get("comments", note.get("comments_count", 0))) or 0,
                "collects": parse_count(note.get("collects", note.get("collected_count", 0))) or 0,
                "shares": parse_count(note.get("shares", note.get("shared_count", 0))) or 0,
                "views": None,
                "content_type": "视频" if is_video else "图文",
                "cover_url": str(note.get("cover") or note.get("cover_url") or ""),
                "work_url": raw_url,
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


def _is_field_value_rows(data: Any) -> bool:
    return (
        isinstance(data, list)
        and len(data) > 0
        and all(isinstance(r, dict) and "field" in r and "value" in r for r in data)
    )


def _parse_youtube_channel_field_value_rows(
    rows: list[dict[str, Any]],
    *,
    anchor_epoch: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse authentic `jackwener/OpenCLI@5ee6512a` `youtube channel` `{field, value}` row table."""
    KNOWN_META_KEYS = {"name", "channelId", "handle", "avatar", "description", "subscribers", "url", "keywords"}
    meta: dict[str, str] = {}
    videos: list[dict[str, Any]] = []
    in_videos_section = False
    saw_known_meta = False

    for row in rows:
        field_name = str(row.get("field") if row.get("field") is not None else "").strip()
        val_str = str(row.get("value") if row.get("value") is not None else "").strip()

        if field_name == "---" or "recent videos" in val_str.lower():
            in_videos_section = True
            continue

        if not in_videos_section:
            if field_name in KNOWN_META_KEYS:
                saw_known_meta = True
                meta[field_name] = val_str
                continue
            # Also check if a video row appeared directly without separator
            maybe_vid = extract_youtube_video_id_from_url(val_str.split("|")[-1].strip()) if "|" in val_str or "youtube.com/" in val_str or "youtu.be/" in val_str else None
            if maybe_vid:
                in_videos_section = True
            else:
                continue

        # Parse pipe-delimited video row: "<duration> | <views_opt> | <published_opt> | https://www.youtube.com/watch?v=<vid>"
        parts = [p.strip() for p in val_str.split("|") if p.strip()]
        if not parts:
            continue
        url_part = ""
        vid: str | None = None
        for seg in reversed(parts):
            extracted = extract_youtube_video_id_from_url(seg)
            if extracted:
                url_part = seg
                vid = extracted
                break
        if not vid:
            raise OpenCLISyncError(f"youtube_channel_video_row_missing_valid_url:{val_str[:160]}")

        row_views: int | None = None
        row_ctime: int | None = None
        for seg in parts:
            if seg == url_part:
                continue
            low = seg.lower()
            if "view" in low or "观看" in low:
                row_views = parse_count(seg, allow_none=True)
            else:
                ts_cand = parse_optional_timestamp(seg, anchor_epoch)
                if ts_cand is not None and ("ago" in low or "前" in low or "just now" in low or "刚刚" in low):
                    row_ctime = ts_cand

        videos.append(
            {
                "video_id": vid,
                "title": field_name,
                "views": row_views,
                "create_time": row_ctime,
                "url": url_part or f"https://www.youtube.com/watch?v={vid}",
            }
        )

    if not saw_known_meta and not videos:
        raise OpenCLISyncError("unrecognized_youtube_channel_field_value_rows")

    return meta, videos


def _parse_youtube_video_detail_data(d_raw: Any, vid: str) -> dict[str, Any]:
    """Parse authentic `jackwener/OpenCLI@5ee6512a` `youtube video <id>` `{field, value}` row list (or structured dict)."""
    KNOWN_VIDEO_FIELDS = {
        "title", "channel", "channelId", "videoId", "views", "likes", "subscribers",
        "channelAvatar", "duration", "publishDate", "category", "description", "keywords",
        "isLive", "thumbnail", "playabilityStatus", "playabilityReason", "membersOnly",
    }
    if isinstance(d_raw, list):
        if not d_raw:
            return {}
        if not _is_field_value_rows(d_raw):
            raise OpenCLISyncError(f"unrecognized_youtube_video_detail_rows:{vid}")
        kv = {str(r["field"]).strip(): r["value"] for r in d_raw}
        if not (set(kv.keys()) & KNOWN_VIDEO_FIELDS):
            raise OpenCLISyncError(f"unrecognized_youtube_video_detail_fields:{vid}")
        return kv

    if isinstance(d_raw, dict):
        KNOWN_DICT_KEYS = KNOWN_VIDEO_FIELDS | {"view_count", "like_count", "comment_count", "published_at", "upload_date", "publish_date", "url"}
        if d_raw and not (set(d_raw.keys()) & KNOWN_DICT_KEYS):
            raise OpenCLISyncError(f"unrecognized_youtube_video_detail_object:{vid}")
        return d_raw

    raise OpenCLISyncError(f"unrecognized_youtube_video_detail_type:{vid}:{type(d_raw).__name__}")


def _parse_youtube_transcript_data(tr_raw: Any, vid: str) -> str:
    """Parse authentic `jackwener/OpenCLI@5ee6512a` `youtube transcript <id>` (`[{timestamp, speaker, text}]` or `[{index, start, end, text}]`)."""
    if isinstance(tr_raw, str):
        return tr_raw.strip()
    if isinstance(tr_raw, list):
        if not tr_raw:
            return ""
        lines: list[str] = []
        for seg in tr_raw:
            if not isinstance(seg, dict) or "text" not in seg:
                raise OpenCLISyncError(f"unrecognized_youtube_transcript_segment:{vid}")
            t = str(seg.get("text") or "").strip()
            if t:
                lines.append(t)
        return "\n".join(lines).strip()
    if isinstance(tr_raw, dict):
        if isinstance(tr_raw.get("text"), str):
            return tr_raw["text"].strip()
        if isinstance(tr_raw.get("segments"), list):
            return _parse_youtube_transcript_data(tr_raw["segments"], vid)
        if tr_raw:
            raise OpenCLISyncError(f"unrecognized_youtube_transcript_object:{vid}")
        return ""
    raise OpenCLISyncError(f"unrecognized_youtube_transcript_type:{vid}:{type(tr_raw).__name__}")


def extract_youtube_channel_video_ids(channel_envelope: dict[str, Any], *, anchor_epoch: int = 1_733_700_000) -> list[str]:
    """Extract ordered video IDs from `opencli youtube channel` envelope so live subcommands
    `youtube video <id>` and `youtube transcript <id>` execute for every discovered video ([P0-05]).
    """
    cdata = check_opencli_envelope(channel_envelope, context="youtube channel")
    if isinstance(cdata, list):
        if not cdata:
            return []
        if _is_field_value_rows(cdata):
            _meta, videos = _parse_youtube_channel_field_value_rows(cdata, anchor_epoch=anchor_epoch)
            return [str(v["video_id"]) for v in videos]
        vids: list[str] = []
        for v in cdata:
            if not isinstance(v, dict) or not (v.get("video_id") or v.get("id")):
                raise OpenCLISyncError("unrecognized_youtube_channel_list_element")
            vids.append(validate_video_identifier(str(v.get("video_id") or v.get("id"))))
        return vids
    if isinstance(cdata, dict):
        vlist = cdata.get("videos") or cdata.get("items")
        if vlist is None:
            if cdata and not any(k in cdata for k in ("channel", "title", "name", "subscriber_count")):
                raise OpenCLISyncError("unrecognized_youtube_channel_object")
            return []
        if not isinstance(vlist, list):
            raise OpenCLISyncError("unrecognized_youtube_channel_videos_type")
        out: list[str] = []
        for v in vlist:
            if not isinstance(v, dict) or not (v.get("video_id") or v.get("id")):
                raise OpenCLISyncError("unrecognized_youtube_channel_video_item")
            out.append(validate_video_identifier(str(v.get("video_id") or v.get("id"))))
        return out
    raise OpenCLISyncError(f"unrecognized_youtube_channel_data_type:{type(cdata).__name__}")


def parse_youtube_opencli(
    channel_id: str,
    channel_envelope: dict[str, Any],
    video_details_by_id: dict[str, dict[str, Any]] | None = None,
    transcripts_by_id: dict[str, dict[str, Any]] | None = None,
    *,
    anchor_epoch: int,
    fallback_name: str = "",
    fallback_followers: int | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    clean_cid = validate_creator_identifier("youtube", channel_id)
    cdata = check_opencli_envelope(channel_envelope, context="youtube channel")

    raw_videos: list[dict[str, Any]] = []
    chan_meta: dict[str, Any] = {}

    if isinstance(cdata, list):
        if cdata:
            if _is_field_value_rows(cdata):
                chan_meta, raw_videos = _parse_youtube_channel_field_value_rows(cdata, anchor_epoch=anchor_epoch)
            else:
                for item in cdata:
                    if not isinstance(item, dict) or not (item.get("video_id") or item.get("id")):
                        raise OpenCLISyncError("unrecognized_youtube_channel_list_item")
                raw_videos = cdata
    elif isinstance(cdata, dict):
        if cdata and not any(k in cdata for k in ("channel", "videos", "items", "title", "name", "subscriber_count", "subscribers")):
            raise OpenCLISyncError("unrecognized_youtube_channel_object")
        chan_meta = cdata.get("channel") if isinstance(cdata.get("channel"), dict) else cdata
        v_cand = cdata.get("videos") if "videos" in cdata else cdata.get("items", [])
        if not isinstance(v_cand, list):
            raise OpenCLISyncError("unrecognized_youtube_channel_videos_field")
        raw_videos = v_cand
    else:
        raise OpenCLISyncError(f"unrecognized_youtube_channel_data_type:{type(cdata).__name__}")

    name = str(chan_meta.get("name") or chan_meta.get("title") or fallback_name or clean_cid)
    raw_subs = chan_meta.get("subscribers", chan_meta.get("subscriber_count", chan_meta.get("followers")))
    followers = parse_count(raw_subs, allow_none=True)
    avatar_url = str(chan_meta.get("avatar") or chan_meta.get("avatar_url") or "")
    profile_url = str(
        chan_meta.get("url")
        or (f"https://www.youtube.com/{clean_cid}" if clean_cid.startswith("@") else f"https://www.youtube.com/channel/{clean_cid}")
    )

    posts: list[dict[str, Any]] = []
    synced_transcripts: list[dict[str, Any]] = []

    for v in raw_videos:
        if not isinstance(v, dict):
            raise OpenCLISyncError("unrecognized_youtube_video_item")
        raw_vid = str(v.get("video_id") or v.get("id") or "").strip()
        if not raw_vid:
            raise OpenCLISyncError("youtube_video_item_missing_id")
        vid = validate_video_identifier(raw_vid)

        detail: dict[str, Any] = {}
        if video_details_by_id and vid in video_details_by_id:
            d_raw = check_opencli_envelope(video_details_by_id[vid], context=f"youtube video {vid}")
            detail = _parse_youtube_video_detail_data(d_raw, vid)

        if followers is None and detail.get("subscribers") is not None:
            followers = parse_count(detail.get("subscribers"), allow_none=True)
        if not avatar_url and detail.get("channelAvatar"):
            avatar_url = str(detail["channelAvatar"])
        if name == clean_cid and detail.get("channel"):
            name = str(detail["channel"])

        # Views: distinguish unknown (`None`) vs genuine `0` ([P0-05])
        detail_views = parse_count(
            detail.get("view_count") if detail.get("view_count") is not None else detail.get("views"),
            allow_none=True,
        )
        chan_views = v.get("views") if "views" in v and isinstance(v.get("views"), int) else parse_count(
            v.get("view_count") if v.get("view_count") is not None else v.get("views"),
            allow_none=True,
        )
        views = detail_views if detail_views is not None else chan_views

        # Likes: distinguish unknown/hidden (`None`) vs genuine `0` ([P0-05])
        detail_likes = parse_count(
            detail.get("like_count") if detail.get("like_count") is not None else detail.get("likes"),
            allow_none=True,
        )
        chan_likes = parse_count(
            v.get("like_count") if v.get("like_count") is not None else v.get("likes"),
            allow_none=True,
        )
        likes = detail_likes if detail_likes is not None else chan_likes

        comments = parse_count(
            detail.get("comment_count", detail.get("comments", v.get("comment_count", v.get("comments")))),
            allow_none=True,
        ) or 0

        ctime = parse_optional_timestamp(
            detail.get("publishDate")
            or detail.get("published_at")
            or detail.get("upload_date")
            or detail.get("publish_date")
            or v.get("published_at")
            or v.get("published_time")
            or v.get("create_time"),
            anchor_epoch,
        )

        tr_text: str | None = None
        if transcripts_by_id and vid in transcripts_by_id and transcripts_by_id[vid] is not None:
            try:
                tr_raw = check_opencli_envelope(transcripts_by_id[vid], context=f"youtube transcript {vid}")
                tr_text = _parse_youtube_transcript_data(tr_raw, vid) or None
            except OpenCLIEmptyResultError:
                tr_text = None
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
            "work_url": str(v.get("url") or f"https://www.youtube.com/watch?v={vid}"),
        }
        if tr_text:
            post_entry["transcript"] = tr_text
        posts.append(post_entry)

    if followers is None and fallback_followers is not None:
        followers = max(0, int(fallback_followers))

    creator_obj = {
        "platform": "youtube",
        "platform_id": clean_cid,
        "name": name,
        "followers": followers,
        "avatar_url": avatar_url,
        "profile_url": profile_url,
    }
    return creator_obj, posts, synced_transcripts


def compute_default_batch_id(
    creators_payload: list[dict[str, Any]],
    works_creators: list[dict[str, Any]],
    *,
    observed_at: str,
) -> str:
    """[P0-07] Include normalized `observed_at` in default batch identity so:
    1. Distinct observations on adjacent days or later runs with identical item values receive distinct batch IDs
       and generate new daily snapshots / allow metrics to return to an earlier value;
    2. Retries reusing the same session `(batch_id, observed_at)` remain 100% idempotent even when `create_time` is absent.
    """
    canonical = json.dumps(
        {"observed_at": observed_at, "c": creators_payload, "w": works_creators},
        sort_keys=True,
        ensure_ascii=False,
    )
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
            "User-Agent": "ViralRadar-OpenCLISync/1.1",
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
    anchor_epoch: int | None = None,
) -> dict[str, Any]:
    """Build standardized `/api/v1/sync/*` payloads from an offline OpenCLI fixture file."""
    norm_obs = normalize_iso_shanghai(observed_at)
    eff_anchor = anchor_epoch if anchor_epoch is not None else anchor_epoch_from_observed_at(norm_obs)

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
        raw_fb_followers = entry.get("followers")
        fb_followers = int(raw_fb_followers) if raw_fb_followers is not None else None
        expected_uid = str(entry.get("uid") or "")

        if plat == "douyin":
            c_obj, posts = parse_douyin_opencli(
                cid,
                resp_env,
                entry.get("profile_response"),
                anchor_epoch=eff_anchor,
                fallback_name=fb_name,
                fallback_followers=fb_followers,
                expected_uid=expected_uid,
            )
        elif plat == "xhs":
            c_obj, posts = parse_xhs_opencli(
                cid,
                resp_env,
                anchor_epoch=eff_anchor,
                fallback_name=fb_name,
                fallback_followers=fb_followers,
            )
        elif plat == "youtube":
            c_obj, posts, trs = parse_youtube_opencli(
                cid,
                resp_env,
                entry.get("video_details"),
                entry.get("transcripts"),
                anchor_epoch=eff_anchor,
                fallback_name=fb_name,
                fallback_followers=fb_followers,
            )
            transcript_items.extend(trs)
        else:
            raise OpenCLISyncError(f"unsupported_platform:{plat}")

        creators_items.append(c_obj)
        works_creators.append({**c_obj, "posts": posts})

    eff_batch_id = batch_id or compute_default_batch_id(creators_items, works_creators, observed_at=norm_obs)
    return {
        "batch_id": eff_batch_id,
        "observed_at": norm_obs,
        "creators_payload": {
            "batch_id": eff_batch_id,
            "observed_at": norm_obs,
            "is_demo": False,
            "items": creators_items,
        },
        "works_payload": {
            "batch_id": eff_batch_id,
            "observed_at": norm_obs,
            "is_demo": False,
            "creators": works_creators,
        },
        "transcripts_payload": (
            {"batch_id": eff_batch_id, "items": transcript_items} if transcript_items else None
        ),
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
    norm_obs = normalize_iso_shanghai(observed_at)
    anchor_epoch = anchor_epoch_from_observed_at(norm_obs)
    synthetic_entries: list[dict[str, Any]] = []
    cached_douyin_profile_env: dict[str, Any] | None = None
    douyin_profile_fetched = False

    for tgt in targets:
        plat_raw = str(tgt.get("platform") or "").strip().lower()
        plat = "xhs" if plat_raw == "xiaohongshu" else plat_raw
        cid = validate_creator_identifier(plat, str(tgt.get("creator_id") or tgt.get("platform_id") or ""))
        raw_fb_followers = tgt.get("followers")
        fb_followers = int(raw_fb_followers) if raw_fb_followers is not None else None

        if plat == "douyin":
            v_env = run_opencli_command(opencli_bin, ["douyin", "user-videos", cid], runner=runner)
            if fetch_profile and not douyin_profile_fetched:
                # [P0-05]: Upstream `opencli douyin profile` accepts NO positional arguments!
                cached_douyin_profile_env = run_opencli_command(opencli_bin, ["douyin", "profile"], runner=runner)
                douyin_profile_fetched = True
            synthetic_entries.append(
                {
                    "platform": "douyin",
                    "creator_id": cid,
                    "uid": tgt.get("uid", ""),
                    "name": tgt.get("name", ""),
                    "followers": fb_followers,
                    "response": v_env,
                    "profile_response": cached_douyin_profile_env if fetch_profile else None,
                }
            )
        elif plat == "xhs":
            u_env = run_opencli_command(opencli_bin, ["xiaohongshu", "user", cid], runner=runner)
            synthetic_entries.append(
                {
                    "platform": "xhs",
                    "creator_id": cid,
                    "name": tgt.get("name", ""),
                    "followers": fb_followers,
                    "response": u_env,
                }
            )
        elif plat == "youtube":
            c_env = run_opencli_command(opencli_bin, ["youtube", "channel", cid], runner=runner)
            video_ids = extract_youtube_channel_video_ids(c_env, anchor_epoch=anchor_epoch)
            v_details: dict[str, Any] = {}
            v_trs: dict[str, Any] = {}
            for vid in video_ids:
                if fetch_video_details:
                    v_details[vid] = run_opencli_command(opencli_bin, ["youtube", "video", vid], runner=runner)
                if fetch_transcript:
                    try:
                        v_trs[vid] = run_opencli_command(opencli_bin, ["youtube", "transcript", vid], runner=runner)
                    except OpenCLIEmptyResultError:
                        # Video genuinely has no captions (`EMPTY_RESULT`); continue without aborting channel sync
                        pass
            synthetic_entries.append(
                {
                    "platform": "youtube",
                    "creator_id": cid,
                    "name": tgt.get("name", ""),
                    "followers": fb_followers,
                    "response": c_env,
                    "video_details": v_details,
                    "transcripts": v_trs,
                }
            )

    return build_sync_bundle_from_fixture(
        {"creators": synthetic_entries},
        observed_at=norm_obs,
        batch_id=batch_id,
        anchor_epoch=anchor_epoch,
    )


def _save_state_atomic(state_path: Path, state_obj: dict[str, Any], secrets: list[str]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    sanitized = redact_secret(json.dumps(state_obj, ensure_ascii=False, indent=2), secrets)
    tmp_path.write_text(sanitized, encoding="utf-8")
    os.replace(tmp_path, state_path)


def _is_stage_terminal_success(http_code: int, resp: Any) -> bool:
    """[R2-P0-04]: Verify a sync stage truly reached a terminal zero-error completion state.
    Rejects HTTP!=200, `in_progress=True` (`running`/`pending` deduplicated claims),
    `completed_with_errors`/`failed`, `error_count > 0`, and `missing_works > 0`.
    """
    if http_code != 200 or not isinstance(resp, dict):
        return False
    if bool(resp.get("in_progress")):
        return False
    st = str(resp.get("status") or "").strip().lower()
    if st not in ("ok", "completed"):
        return False
    if int(resp.get("error_count") or 0) > 0:
        return False
    if int(resp.get("missing_works") or 0) > 0:
        return False
    return True


def _load_resumable_session(state_path: Path | None, target_fingerprint: str) -> dict[str, Any] | None:
    if state_path is None or not state_path.exists():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("completed") is True:
        return None
    if data.get("target_fingerprint") != target_fingerprint:
        return None
    if not isinstance(data.get("bundle"), dict) or not isinstance(data.get("stages"), dict):
        return None
    return data


def main(
    argv: list[str] | None = None,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    parser = argparse.ArgumentParser(description="Viral Radar Local OpenCLI Sync Bridge")
    parser.add_argument("--config", help="Path to creators.json config file")
    parser.add_argument("--platform", choices=["douyin", "xhs", "xiaohongshu", "youtube"], help="Single creator platform")
    parser.add_argument("--creator-id", help="Single creator platform ID (sec_uid / user_id / channel_id)")
    parser.add_argument("--uid", default="", help="Optional Douyin numeric uid for `douyin profile` identity matching")
    parser.add_argument("--name", default="", help="Optional creator fallback name")
    parser.add_argument("--followers", type=int, default=None, help="Optional creator fallback follower count (omit when unknown)")
    parser.add_argument("--fixture", help="Offline OpenCLI JSON fixture path (no Chrome/opencli required)")
    parser.add_argument("--opencli-bin", default=os.environ.get("OPENCLI_BIN", "opencli"))
    parser.add_argument("--fetch-profile", action="store_true", help="Fetch douyin logged-in profile and attach ONLY on identity match")
    parser.add_argument("--fetch-video-details", action="store_true", help="Fetch youtube per-video details")
    parser.add_argument("--fetch-transcript", action="store_true", help="Fetch youtube transcripts/subtitles")
    parser.add_argument("--server", default=os.environ.get("VIRAL_RADAR_SERVER", "http://127.0.0.1:8000"))
    parser.add_argument("--token", default="env:WORKER_API_TOKEN", help="Bearer token or env:WORKER_API_TOKEN")
    parser.add_argument("--batch-id", default=None, help="Optional explicit idempotent batch_id")
    parser.add_argument("--observed-at", default=None, help="Optional ISO-8601 observation timestamp")
    parser.add_argument("--state-file", default=None, help="Optional JSON state file tracking reusable session identity & per-stage completion across retries")
    parser.add_argument("--dry-run", action="store_true", help="Print standardized Sync Payload JSON without sending HTTP requests")
    args = parser.parse_args(argv)

    token = _resolve_token(args.token)
    secrets_list = [token, os.environ.get("WORKER_API_TOKEN", "")]
    state_path = Path(args.state_file) if args.state_file else None

    target_spec = {
        "fixture": str(Path(args.fixture).resolve()) if args.fixture else None,
        "config": str(Path(args.config).resolve()) if args.config else None,
        "platform": args.platform,
        "creator_id": args.creator_id,
        "fetch_profile": bool(args.fetch_profile),
        "fetch_video_details": bool(args.fetch_video_details),
        "fetch_transcript": bool(args.fetch_transcript),
        "explicit_batch_id": args.batch_id,
        "explicit_observed_at": args.observed_at,
    }
    target_fp = hashlib.sha256(json.dumps(target_spec, sort_keys=True).encode("utf-8")).hexdigest()[:20]

    try:
        resumed = _load_resumable_session(state_path, target_fp) if not args.dry_run else None
        if resumed is not None:
            bundle = resumed["bundle"]
            stages: dict[str, bool] = {
                "creators": bool(resumed["stages"].get("creators", False)),
                "works": bool(resumed["stages"].get("works", False)),
                "transcripts": bool(resumed["stages"].get("transcripts", False)),
            }
            stage_responses: dict[str, Any] = dict(resumed.get("stage_responses") or {})
        else:
            obs_at = normalize_iso_shanghai(args.observed_at) if args.observed_at else shanghai_now_iso()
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
                            "uid": args.uid,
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
            stages = {
                "creators": False,
                "works": False,
                "transcripts": bundle.get("transcripts_payload") is None,
            }
            stage_responses = {}
            if state_path is not None and not args.dry_run:
                _save_state_atomic(
                    state_path,
                    {
                        "target_fingerprint": target_fp,
                        "batch_id": bundle["batch_id"],
                        "observed_at": bundle["observed_at"],
                        "completed": False,
                        "stages": stages,
                        "stage_responses": stage_responses,
                        "bundle": bundle,
                    },
                    secrets_list,
                )

        if args.dry_run:
            print(redact_secret(json.dumps(bundle, ensure_ascii=False, indent=2), secrets_list))
            return 0

        if not token:
            sys.stderr.write("ERROR: WORKER_API_TOKEN is required when not running with --dry-run.\n")
            return 2

        base = args.server.rstrip("/")

        def _persist_unfinished_checkpoint(last_error: dict[str, Any] | None = None) -> None:
            if state_path is None:
                return
            payload_state: dict[str, Any] = {
                "target_fingerprint": target_fp,
                "batch_id": bundle["batch_id"],
                "observed_at": bundle["observed_at"],
                "completed": False,
                "stages": stages,
                "stage_responses": stage_responses,
                "bundle": bundle,
            }
            if last_error is not None:
                payload_state["last_error"] = last_error
            _save_state_atomic(state_path, payload_state, secrets_list)

        # Stage 1: Creators
        if not stages["creators"]:
            c_code, c_resp = post_sync_json(f"{base}/api/v1/sync/creators", token, bundle["creators_payload"])
            stage_responses["creators_sync"] = c_resp
            if not _is_stage_terminal_success(c_code, c_resp):
                _persist_unfinished_checkpoint({"stage": "creators", "http_status": c_code, "response": c_resp})
                sys.stderr.write(
                    redact_secret(
                        f"ERROR: /api/v1/sync/creators stage incomplete (HTTP {c_code}): {json.dumps(c_resp, ensure_ascii=False)}\n",
                        secrets_list,
                    )
                )
                return 1
            stages["creators"] = True
            _persist_unfinished_checkpoint()
        else:
            c_resp = stage_responses.get("creators_sync") or {"status": "skipped_completed_stage", "batch_id": bundle["batch_id"]}

        # Stage 2: Works (must reach terminal completion BEFORE transcripts are pushed)
        if not stages["works"]:
            w_code, w_resp = post_sync_json(f"{base}/api/v1/sync/works", token, bundle["works_payload"])
            stage_responses["works_sync"] = w_resp
            if not _is_stage_terminal_success(w_code, w_resp):
                _persist_unfinished_checkpoint({"stage": "works", "http_status": w_code, "response": w_resp})
                sys.stderr.write(
                    redact_secret(
                        f"ERROR: /api/v1/sync/works stage incomplete (HTTP {w_code}): {json.dumps(w_resp, ensure_ascii=False)}\n",
                        secrets_list,
                    )
                )
                return 1
            stages["works"] = True
            _persist_unfinished_checkpoint()
        else:
            w_resp = stage_responses.get("works_sync") or {"status": "skipped_completed_stage", "batch_id": bundle["batch_id"]}

        # Stage 3: Transcripts (optional; executed only after works stage has terminally succeeded)
        tr_resp = None
        if bundle.get("transcripts_payload"):
            if not stages["transcripts"]:
                t_code, tr_resp = post_sync_json(f"{base}/api/v1/sync/transcripts", token, bundle["transcripts_payload"])
                stage_responses["transcripts_sync"] = tr_resp
                if not _is_stage_terminal_success(t_code, tr_resp):
                    _persist_unfinished_checkpoint({"stage": "transcripts", "http_status": t_code, "response": tr_resp})
                    sys.stderr.write(
                        redact_secret(
                            f"ERROR: /api/v1/sync/transcripts stage incomplete (HTTP {t_code}): {json.dumps(tr_resp, ensure_ascii=False)}\n",
                            secrets_list,
                        )
                    )
                    return 1
                stages["transcripts"] = True
            else:
                tr_resp = stage_responses.get("transcripts_sync") or {"status": "skipped_completed_stage", "batch_id": bundle["batch_id"]}

        if state_path is not None:
            _save_state_atomic(
                state_path,
                {
                    "target_fingerprint": target_fp,
                    "batch_id": bundle["batch_id"],
                    "observed_at": bundle["observed_at"],
                    "completed": True,
                    "stages": stages,
                    "stage_responses": stage_responses,
                },
                secrets_list,
            )

        summary = {
            "status": "synced",
            "batch_id": bundle["batch_id"],
            "observed_at": bundle["observed_at"],
            "stages": stages,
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
