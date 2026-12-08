from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import math
import re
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

from app.core.clock import format_shanghai_iso, parse_to_shanghai_dt
from app.core.url_safety import is_valid_platform_work_url, validate_credential_free_endpoint_url

PlatformType = Literal["douyin", "xhs", "youtube"]
GradeType = Literal["T3", "T2", "T1", "low_quality", "ordinary"]
LifeType = Literal["时效", "长青"]

_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

MAX_COMPUTABLE_BUDGET_USD = Decimal("10000.00")
MAX_COMPUTABLE_PRICE_USD = Decimal("100000.00")
L1_APPROVED_MAX_OUTPUT_TOKENS = 512


def _validate_optional_timestamp(val: str | int | float | None) -> str | None:
    """[P1-02] Strictly pre-validate and normalize any incoming observed_at timestamp to +08:00 ISO-8601."""
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError("boolean_not_valid_timestamp")
    if isinstance(val, float) and not math.isfinite(val):
        raise ValueError("non_finite_float_timestamp")
    if isinstance(val, str) and not val.strip():
        return None
    dt = parse_to_shanghai_dt(val)
    return format_shanghai_iso(dt)


def _validate_finite_decimal_str(
    val: str,
    *,
    allow_zero: bool,
    max_val: Decimal,
    field_name: str,
) -> str:
    """[P1-03] Reject NaN, Infinity, negative numbers, and uncomputable magnitudes."""
    s = str(val).strip()
    if not s:
        raise ValueError(f"{field_name}_empty")
    try:
        d = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"invalid_decimal_{field_name}") from exc
    if not d.is_finite():
        raise ValueError(f"non_finite_decimal_{field_name}")
    if allow_zero:
        if d < 0:
            raise ValueError(f"{field_name}_must_be_non_negative")
    else:
        if d <= 0:
            raise ValueError(f"{field_name}_must_be_positive")
    if d > max_val:
        raise ValueError(f"{field_name}_exceeds_max_limit_{max_val}")
    return s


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
    followers: int | None = Field(default=None, ge=0)
    is_active: bool = True
    notes: str = ""
    observed_at: str | None = None

    @field_validator("platform_id")
    @classmethod
    def _strip_pid(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("platform_id_blank")
        return s

    @field_validator("observed_at", mode="before")
    @classmethod
    def _norm_obs(cls, v: Any) -> str | None:
        return _validate_optional_timestamp(v)


class CreatorsImportPayload(BaseModel):
    items: list[CreatorImportItem] = Field(..., min_length=1)
    is_demo: bool = False
    batch_id: str | None = None
    observed_at: str | None = None

    @field_validator("observed_at", mode="before")
    @classmethod
    def _norm_obs(cls, v: Any) -> str | None:
        return _validate_optional_timestamp(v)


class PostImportItem(BaseModel):
    id: str = Field(..., min_length=1, max_length=256)
    title: str = ""
    create_time: int | None = Field(default=None, ge=0)
    likes: int | None = Field(default=None)
    comments: int = Field(default=0)
    collects: int = Field(default=0)
    shares: int = Field(default=0)
    views: int | None = None
    content_type: str = "视频"
    cover_url: str = ""
    work_url: str = ""
    observed_at: str | None = None
    transcript: str | None = None

    @field_validator("id")
    @classmethod
    def _strip_wid(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("post_id_blank")
        return s

    @field_validator("observed_at", mode="before")
    @classmethod
    def _norm_obs(cls, v: Any) -> str | None:
        return _validate_optional_timestamp(v)


class CreatorWithPostsImportItem(BaseModel):
    platform: PlatformType
    platform_id: str = Field(..., min_length=1, max_length=256)
    name: str = ""
    avatar_url: str = ""
    profile_url: str = ""
    followers: int | None = Field(default=None, ge=0)
    observed_at: str | None = None
    posts: list[PostImportItem] = Field(default_factory=list)

    @field_validator("platform_id")
    @classmethod
    def _strip_pid(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("platform_id_blank")
        return s

    @field_validator("observed_at", mode="before")
    @classmethod
    def _norm_obs(cls, v: Any) -> str | None:
        return _validate_optional_timestamp(v)

    @model_validator(mode="after")
    def _validate_posts_work_urls(self) -> "CreatorWithPostsImportItem":
        for p in self.posts:
            if p.work_url and p.work_url.strip():
                if not is_valid_platform_work_url(self.platform, p.work_url):
                    raise ValueError(f"invalid_platform_work_url:{self.platform}:{p.work_url}")
                p.work_url = p.work_url.strip()
        return self


class FlatWorkSyncItem(BaseModel):
    platform: PlatformType
    platform_id: str = Field(..., min_length=1, max_length=256)
    author_name: str = ""
    followers: int | None = Field(default=None, ge=0)
    id: str = Field(..., min_length=1, max_length=256)
    title: str = ""
    create_time: int | None = Field(default=None, ge=0)
    likes: int | None = Field(default=None)
    comments: int = 0
    collects: int = 0
    shares: int = 0
    views: int | None = None
    content_type: str = "视频"
    cover_url: str = ""
    work_url: str = ""
    observed_at: str | None = None
    transcript: str | None = None

    @field_validator("observed_at", mode="before")
    @classmethod
    def _norm_obs(cls, v: Any) -> str | None:
        return _validate_optional_timestamp(v)

    @model_validator(mode="after")
    def _validate_work_url(self) -> "FlatWorkSyncItem":
        if self.work_url and self.work_url.strip():
            if not is_valid_platform_work_url(self.platform, self.work_url):
                raise ValueError(f"invalid_platform_work_url:{self.platform}:{self.work_url}")
            self.work_url = self.work_url.strip()
        return self


class WorksImportPayload(BaseModel):
    batch_id: str | None = None
    observed_at: str | None = None
    is_demo: bool = False
    creators: list[CreatorWithPostsImportItem] = Field(default_factory=list)
    items: list[FlatWorkSyncItem] = Field(default_factory=list)

    @field_validator("observed_at", mode="before")
    @classmethod
    def _norm_obs(cls, v: Any) -> str | None:
        return _validate_optional_timestamp(v)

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
    batch_id: str | None = None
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
    s_m_base: float = Field(default=0.04, gt=0.0, le=100.0)
    a_min_followers: int = Field(default=100_000, gt=0)
    a_m_base: float = Field(default=0.08, gt=0.0, le=100.0)
    b_min_followers: int = Field(default=10_000, gt=0)
    b_m_base: float = Field(default=0.15, gt=0.0, le=100.0)
    c_m_base: float = Field(default=0.30, gt=0.0, le=100.0)

    @model_validator(mode="after")
    def _check_tier_ordering(self) -> "TiersConfig":
        for fval in (self.s_m_base, self.a_m_base, self.b_m_base, self.c_m_base):
            if not math.isfinite(fval):
                raise ValueError("non_finite_m_base")
        if not (self.s_min_followers > self.a_min_followers > self.b_min_followers > 0):
            raise ValueError("tier_followers_must_be_strictly_descending")
        return self


class GradeLadderConfig(BaseModel):
    t3_r: float = Field(default=8.0, gt=0.0, le=100_000.0)
    t3_m_mult: float = Field(default=3.0, gt=0.0, le=100_000.0)
    t2_r: float = Field(default=4.0, gt=0.0, le=100_000.0)
    t2_m_mult: float = Field(default=1.5, gt=0.0, le=100_000.0)
    t1_r: float = Field(default=2.0, gt=0.0, le=100_000.0)
    t1_m_mult: float = Field(default=1.0, gt=0.0, le=100_000.0)

    @model_validator(mode="after")
    def _check_ladder_ordering(self) -> "GradeLadderConfig":
        for fval in (self.t3_r, self.t3_m_mult, self.t2_r, self.t2_m_mult, self.t1_r, self.t1_m_mult):
            if not math.isfinite(fval):
                raise ValueError("non_finite_grade_ladder_value")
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
    target_fingerprint: str | None = None

    @field_validator("base_url")
    @classmethod
    def _clean_confirmed_url(cls, v: str) -> str:
        return validate_credential_free_endpoint_url(v)


class L1SettingsConfig(BaseModel):
    daily_budget_usd: str = "0.50"
    daily_max_count: int = Field(default=100, ge=1, le=100_000)
    base_url: str = "https://api.deepseek.com/v1"
    model: str = Field(default="deepseek-flash", min_length=1, max_length=200)
    pricing_mode: Literal["token", "fixed"] = "token"
    price_in_per_1m: str | None = "0.30"
    price_out_per_1m: str | None = "1.20"
    fixed_call_cost_usd: str | None = None
    # [P1-03] Strictly enforce approved production ceiling max_output_tokens <= 512!
    max_output_tokens: int = Field(default=512, ge=1, le=L1_APPROVED_MAX_OUTPUT_TOKENS)
    # Note ([P0-01]): `confirm_active_pricing` is ONLY accepted when explicitly True on intentional pricing setup,
    # NEVER auto-sent by ordinary UI settings saves; dedicated `/api/v1/settings/l1/confirm-pricing` is preferred.
    confirm_active_pricing: bool = False
    pricing_confirmed_for: PricingConfirmedFor | None = None

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, v: str) -> str:
        return validate_credential_free_endpoint_url(v)

    @field_validator("daily_budget_usd")
    @classmethod
    def _validate_non_negative_budget(cls, v: str) -> str:
        return _validate_finite_decimal_str(
            v, allow_zero=True, max_val=MAX_COMPUTABLE_BUDGET_USD, field_name="daily_budget_usd"
        )

    @field_validator("price_in_per_1m", "price_out_per_1m", "fixed_call_cost_usd")
    @classmethod
    def _validate_optional_price(cls, v: str | None) -> str | None:
        if v is None or str(v).strip() == "":
            return None
        return _validate_finite_decimal_str(
            str(v), allow_zero=True, max_val=MAX_COMPUTABLE_PRICE_USD, field_name="l1_price"
        )


class L1ConfirmPricingPayload(BaseModel):
    """[P0-01] Dedicated standalone confirmation payload after user inspects effective target & exact rates."""

    base_url: str
    model: str = Field(..., min_length=1, max_length=200)
    pricing_mode: Literal["token", "fixed"]
    price_in_per_1m: str | None = None
    price_out_per_1m: str | None = None
    fixed_call_cost_usd: str | None = None

    @field_validator("base_url")
    @classmethod
    def _clean_url(cls, v: str) -> str:
        return validate_credential_free_endpoint_url(v)

    @field_validator("price_in_per_1m", "price_out_per_1m", "fixed_call_cost_usd")
    @classmethod
    def _validate_pos_price(cls, v: str | None) -> str | None:
        if v is None or str(v).strip() == "":
            return None
        return _validate_finite_decimal_str(
            str(v), allow_zero=False, max_val=MAX_COMPUTABLE_PRICE_USD, field_name="confirmed_price"
        )


class L2SettingsConfig(BaseModel):
    auto_enqueue_min_grade: Literal["T3", "T2", "T1"] = "T2"
    daily_max_count: int = Field(default=5, ge=1, le=1000)
    lease_minutes: int = Field(default=30, ge=1, le=1440)


class SettingsUpdatePayload(BaseModel):
    scan_schedule: ScanScheduleConfig | None = None
    scoring: ScoringConfig | None = None
    l1: L1SettingsConfig | None = None
    l2: L2SettingsConfig | None = None
