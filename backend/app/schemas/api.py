from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

PlatformType = Literal["douyin", "xhs", "youtube"]
GradeType = Literal["T3", "T2", "T1", "low_quality", "ordinary"]
LifeType = Literal["时效", "长青"]

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class L1ResultSchema(BaseModel):
    """Strictly 6-field L1 JSON schema (additionalProperties: false, strict types)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    summary: StrictStr = Field(..., min_length=1, max_length=280)
    factors: list[StrictStr] = Field(..., min_length=1, max_length=4)
    confidence: StrictFloat | StrictInt = Field(..., ge=0.0, le=1.0)
    caveats: list[StrictStr] = Field(..., min_length=0, max_length=3)
    life: Literal["时效", "长青"]
    life_reason: StrictStr = Field(..., min_length=1, max_length=120)

    @field_validator("summary", "life_reason")
    @classmethod
    def _non_blank_str(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must_not_be_blank")
        return v

    @field_validator("factors")
    @classmethod
    def _non_blank_factors(cls, items: list[str]) -> list[str]:
        for item in items:
            if not item.strip():
                raise ValueError("factor_item_must_not_be_blank")
        return items

    @field_validator("confidence", mode="before")
    @classmethod
    def _reject_bool_confidence(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("boolean_not_allowed_for_confidence")
        return v


def try_parse_6_field_l1_json(raw_text: str) -> L1ResultSchema:
    """Strip optional markdown code fence and strictly validate 6-field L1 JSON."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise ValueError("empty_l1_response")
    cleaned = raw_text.strip()
    m = _CODE_FENCE_RE.match(cleaned)
    if m:
        cleaned = m.group(1).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid_json:{exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("l1_json_must_be_object")
    return L1ResultSchema.model_validate(parsed)


# --- Creators & Import Schemas ---


class CreatorCreatePayload(BaseModel):
    platform: PlatformType
    platform_id: str = Field(..., min_length=1, max_length=256)
    name: str = Field(default="", max_length=200)
    avatar_url: str = Field(default="", max_length=2000)
    profile_url: str = Field(default="", max_length=2000)
    followers: int = Field(default=0, ge=0)
    is_active: bool = True
    notes: str = Field(default="", max_length=2000)
    is_demo: bool = False

    @field_validator("platform_id")
    @classmethod
    def _strip_pid(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("platform_id_blank")
        return s


class CreatorUpdatePayload(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    avatar_url: str | None = Field(default=None, max_length=2000)
    profile_url: str | None = Field(default=None, max_length=2000)
    followers: int | None = Field(default=None, ge=0)
    is_active: bool | None = None
    notes: str | None = Field(default=None, max_length=2000)


class CreatorImportItem(BaseModel):
    platform: PlatformType
    platform_id: str = Field(..., min_length=1, max_length=256)
    name: str = ""
    avatar_url: str = ""
    profile_url: str = ""
    followers: int = Field(default=0, ge=0)
    is_active: bool = True
    notes: str = ""
    observed_at: str | int | float | None = None

    @field_validator("platform_id")
    @classmethod
    def _strip_pid(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("platform_id_blank")
        return s


class CreatorsImportPayload(BaseModel):
    items: list[CreatorImportItem] = Field(..., min_length=1)
    is_demo: bool = False
    batch_id: str | None = None
    observed_at: str | int | float | None = None


class PostImportItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=256)
    title: str = ""
    create_time: int = Field(default=0, ge=0)
    likes: int = Field(default=0)
    comments: int = Field(default=0)
    collects: int = Field(default=0)
    shares: int = Field(default=0)
    views: int | None = None
    content_type: str = "视频"
    cover_url: str = ""
    work_url: str = ""
    observed_at: str | int | float | None = None
    transcript: str | None = None

    @field_validator("id")
    @classmethod
    def _strip_wid(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("post_id_blank")
        return s


class CreatorWithPostsImportItem(BaseModel):
    platform: PlatformType
    platform_id: str = Field(..., min_length=1, max_length=256)
    name: str = ""
    avatar_url: str = ""
    profile_url: str = ""
    followers: int | None = 0
    observed_at: str | int | float | None = None
    posts: list[PostImportItem] = Field(default_factory=list)

    @field_validator("platform_id")
    @classmethod
    def _strip_pid(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("platform_id_blank")
        return s


class FlatWorkSyncItem(BaseModel):
    platform: PlatformType
    platform_id: str = Field(..., min_length=1, max_length=256)
    author_name: str = ""
    followers: int | None = None
    id: str = Field(..., min_length=1, max_length=256)
    title: str = ""
    create_time: int = Field(default=0, ge=0)
    likes: int = 0
    comments: int = 0
    collects: int = 0
    shares: int = 0
    views: int | None = None
    content_type: str = "视频"
    cover_url: str = ""
    work_url: str = ""
    observed_at: str | int | float | None = None
    transcript: str | None = None


class WorksImportPayload(BaseModel):
    batch_id: str | None = None
    observed_at: str | int | float | None = None
    is_demo: bool = False
    creators: list[CreatorWithPostsImportItem] = Field(default_factory=list)
    items: list[FlatWorkSyncItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_non_empty(self) -> "WorksImportPayload":
        if not self.creators and not self.items:
            raise ValueError("either_creators_or_items_required")
        return self


class SyncTranscriptItem(BaseModel):
    platform: PlatformType
    platform_work_id: str = Field(..., min_length=1, max_length=256)
    content: str = Field(..., min_length=1)
    language: str = "zh"
    source: Literal["whisper", "paraformer", "mock"] = "whisper"
    is_demo: bool = False


class SyncTranscriptsPayload(BaseModel):
    items: list[SyncTranscriptItem] = Field(..., min_length=1)


# --- Scan Trigger ---


class ScanTriggerPayload(BaseModel):
    scope: str = Field(default="all")

    @field_validator("scope")
    @classmethod
    def _validate_scope(cls, v: str) -> str:
        s = v.strip()
        if s == "all":
            return s
        if s.startswith("platform:") and s.split(":", 1)[1] in ("douyin", "xhs", "youtube"):
            return s
        if s.startswith("creator:") and s.split(":", 1)[1].isdigit():
            return s
        raise ValueError(f"invalid_scan_scope:{v}")


# --- Transcript Schemas ---


class ManualTranscriptPayload(BaseModel):
    content: str = Field(..., min_length=1, max_length=200_000)
    language: str = Field(default="zh", max_length=32)

    @field_validator("content")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("transcript_content_blank")
        return v


class TranscriptExtractPayload(BaseModel):
    force_overwrite_manual: bool = False


# --- SOP Schemas ---


class SopCreatePayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    category: str = Field(default="通用", max_length=100)
    platforms: list[PlatformType] = Field(default_factory=list)
    life: LifeType = "长青"
    hook_formula: str = Field(default="", max_length=4000)
    structure_template: str = Field(default="", max_length=8000)
    triggers: list[str] = Field(default_factory=list)
    checklist: list[str] = Field(default_factory=list)
    anti_patterns: str = Field(default="", max_length=4000)
    notes: str = Field(default="", max_length=4000)
    primary_work_id: int | None = None
    source_analysis_id: int | None = None

    @field_validator("title")
    @classmethod
    def _title_non_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("sop_title_blank")
        return v.strip()


class SopUpdatePayload(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    platforms: list[PlatformType] | None = None
    life: LifeType | None = None
    hook_formula: str | None = Field(default=None, max_length=4000)
    structure_template: str | None = Field(default=None, max_length=8000)
    triggers: list[str] | None = None
    checklist: list[str] | None = None
    anti_patterns: str | None = Field(default=None, max_length=4000)
    notes: str | None = Field(default=None, max_length=4000)


# --- L2 Worker Schemas ---


class L2ClaimPayload(BaseModel):
    worker_id: str = Field(default="default-worker", min_length=1, max_length=128)
    limit: int = Field(default=1, ge=1, le=20)


class SuggestedSopPayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    category: str = "通用"
    platforms: list[PlatformType] = Field(default_factory=list)
    life: LifeType = "长青"
    hook_formula: str = ""
    structure_template: str = ""
    triggers: list[str] = Field(default_factory=list)
    checklist: list[str] = Field(default_factory=list)
    anti_patterns: str = ""
    notes: str = ""


class L2SubmitPayload(BaseModel):
    lease_token: str = Field(..., min_length=8, max_length=128)
    hook: str = Field(..., min_length=1)
    structure: str = Field(..., min_length=1)
    triggers: list[str] | str
    replicable_elements: list[str] | str
    non_replicable_context: str = Field(..., min_length=1)
    verdict_summary: str = ""
    life: LifeType | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    model_name: str = "external-l2-worker"
    auto_create_sop: bool = False
    suggested_sop: SuggestedSopPayload | None = None

    @field_validator("hook", "structure", "non_replicable_context")
    @classmethod
    def _non_empty_text(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("required_l2_field_blank")
        return v

    @field_validator("triggers", "replicable_elements")
    @classmethod
    def _non_empty_list_or_str(cls, v: list[str] | str) -> list[str] | str:
        if isinstance(v, str):
            if not v.strip():
                raise ValueError("required_l2_field_blank")
            return v
        cleaned = [s for s in v if isinstance(s, str) and s.strip()]
        if not cleaned:
            raise ValueError("required_l2_list_empty")
        return cleaned


class L2FailPayload(BaseModel):
    lease_token: str = Field(..., min_length=8, max_length=128)
    error_message: str = Field(default="worker_reported_failure", max_length=1000)


# --- Settings Schemas ---


class ScanScheduleConfig(BaseModel):
    douyin: str = "20:00"
    xhs: str = "20:10"
    youtube: str = "20:20"
    enabled: bool = True

    @field_validator("douyin", "xhs", "youtube")
    @classmethod
    def _check_hhmm(cls, v: str) -> str:
        s = v.strip()
        if not _HHMM_RE.match(s):
            raise ValueError(f"invalid_time_hhmm:{v}")
        return s


class TiersConfig(BaseModel):
    s_min_followers: int = Field(default=1_000_000, gt=0)
    s_m_base: float = Field(default=0.04, gt=0.0)
    a_min_followers: int = Field(default=100_000, gt=0)
    a_m_base: float = Field(default=0.08, gt=0.0)
    b_min_followers: int = Field(default=10_000, gt=0)
    b_m_base: float = Field(default=0.15, gt=0.0)
    c_m_base: float = Field(default=0.30, gt=0.0)

    @model_validator(mode="after")
    def _check_tier_ordering(self) -> "TiersConfig":
        if not (self.s_min_followers > self.a_min_followers > self.b_min_followers > 0):
            raise ValueError("tier_followers_must_be_strictly_descending")
        return self


class GradeLadderConfig(BaseModel):
    t3_r: float = Field(default=8.0, gt=0.0)
    t3_m_mult: float = Field(default=3.0, gt=0.0)
    t2_r: float = Field(default=4.0, gt=0.0)
    t2_m_mult: float = Field(default=1.5, gt=0.0)
    t1_r: float = Field(default=2.0, gt=0.0)
    t1_m_mult: float = Field(default=1.0, gt=0.0)

    @model_validator(mode="after")
    def _check_ladder_ordering(self) -> "GradeLadderConfig":
        if not (self.t3_r > self.t2_r > self.t1_r > 0):
            raise ValueError("grade_r_thresholds_must_satisfy_T3>T2>T1>0")
        if not (self.t3_m_mult > self.t2_m_mult > self.t1_m_mult > 0):
            raise ValueError("grade_m_multipliers_must_satisfy_T3>T2>T1>0")
        return self


class ScoringConfig(BaseModel):
    youtube_core_metric: Literal["views", "likes"] = "views"
    baseline_window: int = Field(default=20, ge=1, le=200)
    tiers: TiersConfig = Field(default_factory=TiersConfig)
    grade_ladder: GradeLadderConfig = Field(default_factory=GradeLadderConfig)


class PricingConfirmedFor(BaseModel):
    base_url: str
    model: str
    pricing_mode: Literal["token", "fixed"]


class L1SettingsConfig(BaseModel):
    daily_budget_usd: str = "0.50"
    daily_max_count: int = Field(default=100, ge=1, le=100_000)
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-flash"
    pricing_mode: Literal["token", "fixed"] = "token"
    price_in_per_1m: str | None = "0.30"
    price_out_per_1m: str | None = "1.20"
    fixed_call_cost_usd: str | None = None
    max_output_tokens: int = Field(default=512, ge=64, le=4096)
    confirm_active_pricing: bool = False
    pricing_confirmed_for: PricingConfirmedFor | None = None

    @field_validator("daily_budget_usd")
    @classmethod
    def _validate_non_negative_budget(cls, v: str) -> str:
        try:
            d = Decimal(str(v))
        except InvalidOperation as exc:
            raise ValueError("invalid_decimal_budget") from exc
        if d < 0:
            raise ValueError("daily_budget_usd_must_be_non_negative")
        return str(v)

    @field_validator("price_in_per_1m", "price_out_per_1m", "fixed_call_cost_usd")
    @classmethod
    def _validate_optional_price(cls, v: str | None) -> str | None:
        if v is None or str(v).strip() == "":
            return None
        try:
            d = Decimal(str(v))
        except InvalidOperation as exc:
            raise ValueError("invalid_decimal_price") from exc
        if d < 0:
            raise ValueError("price_cannot_be_negative")
        return str(v)


class L2SettingsConfig(BaseModel):
    auto_enqueue_min_grade: Literal["T3", "T2", "T1"] = "T2"
    daily_max_count: int = Field(default=5, ge=1, le=1000)
    lease_minutes: int = Field(default=30, ge=1, le=1440)


class SettingsUpdatePayload(BaseModel):
    scan_schedule: ScanScheduleConfig | None = None
    scoring: ScoringConfig | None = None
    l1: L1SettingsConfig | None = None
    l2: L2SettingsConfig | None = None
