from __future__ import annotations

from typing import Any

from app.core.clock import Clock
from app.core.config import AppConfig
from app.core.redaction import SecretRedactor
from app.core.safe_media import SafeMediaError, SafeMediaFetcher
from app.db.sqlite import SQLiteCoordinator
from app.services.ingestion_service import enqueue_or_promote_manual_task_in_tx
from app.transcripts.base import TranscriptExtractionError, TranscriptExtractionResult, is_image_only_content_type
from app.transcripts.llm_proofread import proofread_transcript_with_llm
from app.transcripts.mock import MockTranscriptExtractor
from app.transcripts.qushuiyin_paraformer import QushuiyinParaformerExtractor
from app.transcripts.tikhub_dashscope import TikHubDashScopeExtractor
from app.transcripts.tikhub_local_whisper import TikHubLocalWhisperExtractor
from app.transcripts.ytdlp_whisper import YtDlpWhisperExtractor


class TranscriptService:
    """Async transcript extraction & highest-priority manual transcript protection pipeline."""

    def __init__(
        self,
        db: SQLiteCoordinator,
        config: AppConfig,
        clock: Clock,
        redactor: SecretRedactor,
        media_fetcher: SafeMediaFetcher | None = None,
        douyin_xhs_extractor: QushuiyinParaformerExtractor | None = None,
        youtube_extractor: YtDlpWhisperExtractor | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._clock = clock
        self._redactor = redactor
        self._media_fetcher = media_fetcher or SafeMediaFetcher()
        self._mock = MockTranscriptExtractor()
        self._douyin_xhs = douyin_xhs_extractor
        self._youtube = youtube_extractor

    def _get_douyin_xhs_extractor(self) -> QushuiyinParaformerExtractor:
        if self._douyin_xhs is not None:
            return self._douyin_xhs
        return QushuiyinParaformerExtractor(
            qushuiyin_api_key=self._config.qushuiyin_api_key,
            qushuiyin_api_url=self._config.qushuiyin_api_url,
            dashscope_api_key=self._config.dashscope_api_key,
            dashscope_base_url=self._config.dashscope_base_url,
            media_fetcher=self._media_fetcher,
        )

    def _get_tikhub_dashscope_extractor(self) -> TikHubDashScopeExtractor:
        return TikHubDashScopeExtractor(
            tikhub_api_key=self._config.tikhub_api_key,
            tikhub_base_url=self._config.tikhub_base_url,
            dashscope_api_key=self._config.dashscope_api_key,
            dashscope_base_url=self._config.dashscope_base_url,
            dashscope_asr_model=self._config.dashscope_asr_model,
            ffmpeg_bin=self._config.ffmpeg_bin,
            media_fetcher=self._media_fetcher,
        )

    def _get_tikhub_local_whisper_extractor(self) -> TikHubLocalWhisperExtractor:
        return TikHubLocalWhisperExtractor(
            tikhub_api_key=self._config.tikhub_api_key,
            tikhub_base_url=self._config.tikhub_base_url,
            media_fetcher=self._media_fetcher,
            sensevoice_model_dir=self._config.sensevoice_model_dir,
            silero_vad_model=self._config.silero_vad_model,
            mlx_whisper_bin=self._config.mlx_whisper_bin,
            mlx_whisper_model=self._config.mlx_whisper_model,
            whisper_cli_bin=self._config.whisper_cli_bin,
            whisper_cli_model=self._config.whisper_cli_model,
            whisper_api_key=self._config.whisper_api_key,
            whisper_base_url=self._config.whisper_base_url,
            whisper_model=self._config.whisper_model,
            ffmpeg_bin=self._config.ffmpeg_bin,
        )

    def is_platform_asr_ready(self, platform: str, is_demo: bool = False) -> bool:
        """Return True if automatic transcript extraction can run for this platform in the current configuration."""
        if is_demo or self._config.transcript_mode == "mock":
            return True
        if platform in ("douyin", "xhs"):
            ready, _missing = self._config.check_douyin_xhs_asr_readiness()
            return ready or self._config.is_tikhub_dashscope_ready() or self._config.is_tikhub_local_whisper_ready()
        if platform == "youtube":
            ready, _reason = self._config.check_youtube_asr_readiness()
            return ready
        return False

    def _get_youtube_extractor(self) -> YtDlpWhisperExtractor:
        if self._youtube is not None:
            return self._youtube
        return YtDlpWhisperExtractor(
            ytdlp_bin=self._config.ytdlp_bin,
            whisper_api_key=self._config.whisper_api_key,
            whisper_base_url=self._config.whisper_base_url,
            whisper_model=self._config.whisper_model,
            whisper_cli_bin=self._config.whisper_cli_bin,
        )

    def save_manual_transcript(self, work_id: int, content: str, language: str = "zh") -> dict[str, Any]:
        """Save user-pasted/edited manual transcript (`source = 'manual'`), mark work as protected research asset,
        and cancel any pending auto transcript queue items.
        """
        now_iso = self._clock.now_shanghai_iso()
        clean_text = content.strip()

        with self._db.write_transaction() as conn:
            wrow = conn.execute("SELECT id FROM works WHERE id = ?", (work_id,)).fetchone()
            if not wrow:
                raise KeyError(f"work_not_found:{work_id}")

            conn.execute(
                "INSERT INTO transcripts(work_id, status, source, content, language, error_message, created_at, updated_at) "
                "VALUES (?, 'completed', 'manual', ?, ?, NULL, ?, ?) "
                "ON CONFLICT(work_id) DO UPDATE SET "
                "    status = 'completed', source = 'manual', content = excluded.content, "
                "    language = excluded.language, error_message = NULL, updated_at = excluded.updated_at",
                (work_id, clean_text, language, now_iso, now_iso),
            )
            conn.execute(
                "UPDATE works SET is_protected_asset = 1, updated_at = ? WHERE id = ?",
                (now_iso, work_id),
            )
            conn.execute(
                "UPDATE analysis_queue SET status = 'cancelled', updated_at = ? "
                "WHERE work_id = ? AND task_type = 'transcript' AND status = 'pending'",
                (now_iso, work_id),
            )
            row = conn.execute("SELECT * FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
            return dict(row)

    def trigger_manual_extract(self, work_id: int, force_overwrite_manual: bool = False) -> dict[str, Any]:
        now_iso = self._clock.now_shanghai_iso()
        with self._db.write_transaction() as conn:
            wrow = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not wrow:
                raise KeyError(f"work_not_found:{work_id}")

            if is_image_only_content_type(str(wrow["content_type"])):
                tr = conn.execute("SELECT * FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
                if not tr:
                    conn.execute(
                        "INSERT INTO transcripts(work_id, status, source, content, created_at, updated_at) "
                        "VALUES (?, 'not_applicable', 'none', NULL, ?, ?)",
                        (work_id, now_iso, now_iso),
                    )
                elif tr["source"] != "manual" or force_overwrite_manual:
                    conn.execute(
                        "UPDATE transcripts SET status = 'not_applicable', source = 'none', content = NULL, "
                        "error_message = NULL, updated_at = ? WHERE id = ?",
                        (now_iso, tr["id"]),
                    )
                return {"status": "not_applicable", "work_id": work_id}

            tr = conn.execute("SELECT * FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
            if not tr:
                conn.execute(
                    "INSERT INTO transcripts(work_id, status, source, content, created_at, updated_at) "
                    "VALUES (?, 'pending', 'none', NULL, ?, ?)",
                    (work_id, now_iso, now_iso),
                )
            elif tr["source"] != "manual" or force_overwrite_manual:
                conn.execute(
                    "UPDATE transcripts SET status = 'pending', error_message = NULL, updated_at = ? WHERE id = ?",
                    (now_iso, tr["id"]),
                )

            return enqueue_or_promote_manual_task_in_tx(
                conn,
                self._clock,
                work_id=work_id,
                task_type="transcript",
                priority_grade=str(wrow["grade"]),
                work_create_time=int(wrow["create_time"]),
                force_overwrite=force_overwrite_manual,
            )

    def process_one_task(self, target_queue_id: int | None = None) -> dict[str, Any] | None:
        """Claim and execute one pending transcript task while honoring manual transcript write-back precedence."""
        now_iso = self._clock.now_shanghai_iso()
        with self._db.write_transaction() as conn:
            if target_queue_id is not None:
                qrow = conn.execute(
                    "SELECT * FROM analysis_queue WHERE id = ? AND task_type = 'transcript' AND status = 'pending'",
                    (target_queue_id,),
                ).fetchone()
            else:
                qrow = conn.execute(
                    "SELECT * FROM analysis_queue WHERE task_type = 'transcript' AND status = 'pending' "
                    "ORDER BY priority_rank DESC, work_create_time DESC, id ASC LIMIT 1"
                ).fetchone()
            if not qrow:
                return None

            queue_id = int(qrow["id"])
            work_id = int(qrow["work_id"])
            force_overwrite = int(qrow["force_overwrite_manual"]) == 1
            wrow = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not wrow:
                conn.execute(
                    "UPDATE analysis_queue SET status = 'cancelled', updated_at = ? WHERE id = ?",
                    (now_iso, queue_id),
                )
                return None

            # Check image-only content_type shortcut
            if is_image_only_content_type(str(wrow["content_type"])):
                tr = conn.execute("SELECT id, source FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
                if not tr:
                    conn.execute(
                        "INSERT INTO transcripts(work_id, status, source, content, created_at, updated_at) "
                        "VALUES (?, 'not_applicable', 'none', NULL, ?, ?)",
                        (work_id, now_iso, now_iso),
                    )
                elif tr["source"] != "manual" or force_overwrite:
                    conn.execute(
                        "UPDATE transcripts SET status = 'not_applicable', source = 'none', content = NULL, "
                        "error_message = NULL, updated_at = ? WHERE id = ?",
                        (now_iso, tr["id"]),
                    )
                conn.execute(
                    "UPDATE analysis_queue SET status = 'completed', completed_date = ?, updated_at = ? WHERE id = ?",
                    (self._clock.today_shanghai_str(), now_iso, queue_id),
                )
                return {"queue_id": queue_id, "work_id": work_id, "status": "not_applicable"}

            tr = conn.execute("SELECT id, source FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
            if tr and tr["source"] == "manual" and not force_overwrite:
                conn.execute(
                    "UPDATE analysis_queue SET status = 'cancelled', updated_at = ? WHERE id = ?",
                    (now_iso, queue_id),
                )
                return {"queue_id": queue_id, "work_id": work_id, "status": "preserved_manual"}

            conn.execute(
                "UPDATE analysis_queue SET status = 'processing', updated_at = ? WHERE id = ?",
                (now_iso, queue_id),
            )
            if not tr:
                conn.execute(
                    "INSERT INTO transcripts(work_id, status, source, content, created_at, updated_at) "
                    "VALUES (?, 'processing', 'none', NULL, ?, ?)",
                    (work_id, now_iso, now_iso),
                )
            elif tr["source"] != "manual":
                conn.execute(
                    "UPDATE transcripts SET status = 'processing', updated_at = ? WHERE id = ?",
                    (now_iso, tr["id"]),
                )

            platform = str(wrow["platform"])
            platform_work_id = str(wrow["platform_work_id"])
            work_url = str(wrow["work_url"])
            title = str(wrow["title"])
            is_demo = int(wrow["is_demo"])

        # Execute extraction OUTSIDE write transaction!
        return self._execute_and_commit_extraction(
            queue_id=queue_id,
            work_id=work_id,
            platform=platform,
            platform_work_id=platform_work_id,
            work_url=work_url,
            title=title,
            is_demo=is_demo,
            force_overwrite=force_overwrite,
        )

    def _execute_and_commit_extraction(
        self,
        *,
        queue_id: int,
        work_id: int,
        platform: str,
        platform_work_id: str = "",
        work_url: str,
        title: str,
        is_demo: int,
        force_overwrite: bool,
    ) -> dict[str, Any]:
        mode = self._config.transcript_mode
        extracted: TranscriptExtractionResult | None = None
        skipped_reason: str | None = None
        err_msg: str | None = None

        try:
            if mode == "mock":
                extracted = self._mock.extract(platform, work_url, title)
            elif mode == "auto":
                if platform in ("douyin", "xhs"):
                    if self._douyin_xhs is not None:
                        # Explicit test double / pre-wired extractor provided
                        extracted = self._douyin_xhs.extract(platform, work_url, title)
                    else:
                        ready, missing = self._config.check_douyin_xhs_asr_readiness()
                        if ready:
                            extracted = self._get_douyin_xhs_extractor().extract(platform, work_url, title)
                        elif self._config.is_tikhub_dashscope_ready():
                            extracted = self._get_tikhub_dashscope_extractor().extract(
                                platform, work_url, title, platform_work_id=platform_work_id
                            )
                        elif self._config.is_tikhub_local_whisper_ready():
                            extracted = self._get_tikhub_local_whisper_extractor().extract(
                                platform, work_url, title, platform_work_id=platform_work_id
                            )
                        elif is_demo == 1:
                            extracted = self._mock.extract(platform, work_url, title)
                        else:
                            skipped_reason = f"missing_credentials:{','.join(missing)}"
                elif platform == "youtube":
                    yt_ext = self._get_youtube_extractor()
                    ok, reason = yt_ext.is_configured()
                    if ok:
                        extracted = yt_ext.extract(platform, work_url, title)
                    elif is_demo == 1:
                        extracted = self._mock.extract(platform, work_url, title)
                    else:
                        skipped_reason = f"missing_credentials:{reason}"
            else:  # live
                if platform in ("douyin", "xhs"):
                    if self._douyin_xhs is not None:
                        extracted = self._douyin_xhs.extract(platform, work_url, title)
                    else:
                        ready, _missing = self._config.check_douyin_xhs_asr_readiness()
                        if ready:
                            extracted = self._get_douyin_xhs_extractor().extract(platform, work_url, title)
                        elif self._config.is_tikhub_dashscope_ready():
                            extracted = self._get_tikhub_dashscope_extractor().extract(
                                platform, work_url, title, platform_work_id=platform_work_id
                            )
                        elif self._config.is_tikhub_local_whisper_ready():
                            extracted = self._get_tikhub_local_whisper_extractor().extract(
                                platform, work_url, title, platform_work_id=platform_work_id
                            )
                        else:
                            extracted = self._get_douyin_xhs_extractor().extract(platform, work_url, title)
                elif platform == "youtube":
                    extracted = self._get_youtube_extractor().extract(platform, work_url, title)
                else:
                    raise TranscriptExtractionError(f"unsupported_platform:{platform}")
        except (TranscriptExtractionError, SafeMediaError, Exception) as exc:
            err_msg = self._redactor.redact_text(f"{type(exc).__name__}:{exc}")

        if (
            extracted is not None
            and extracted.source != "mock"
            and is_demo == 0
            and self._config.transcript_llm_proofread
            and self._config.effective_l1_api_key
        ):
            proofread_text = proofread_transcript_with_llm(
                extracted.content,
                title=title,
                base_url=self._config.l1_base_url_env or "https://api.deepseek.com/v1",
                api_key=self._config.effective_l1_api_key,
                model=self._config.l1_model_env or "deepseek-flash",
            )
            if proofread_text:
                extracted = TranscriptExtractionResult(
                    content=proofread_text,
                    source=extracted.source,
                    language=extracted.language,
                    duration_sec=extracted.duration_sec,
                )

        return self.commit_extraction_result(
            queue_id=queue_id,
            work_id=work_id,
            extracted=extracted,
            skipped_reason=skipped_reason,
            error_message=err_msg,
            force_overwrite=force_overwrite,
        )

    def commit_extraction_result(
        self,
        *,
        queue_id: int,
        work_id: int,
        extracted: TranscriptExtractionResult | None,
        skipped_reason: str | None = None,
        error_message: str | None = None,
        force_overwrite: bool = False,
    ) -> dict[str, Any]:
        """Write back background ASR result while strictly honoring Manual Precedence (`source == 'manual'`)."""
        now_iso = self._clock.now_shanghai_iso()
        today = self._clock.today_shanghai_str()

        with self._db.write_transaction() as conn:
            cur_tr = conn.execute(
                "SELECT id, status, source, content FROM transcripts WHERE work_id = ?",
                (work_id,),
            ).fetchone()

            # Highest priority guard: NEVER overwrite a manual transcript saved while background ASR was running!
            if cur_tr and cur_tr["source"] == "manual" and not force_overwrite:
                conn.execute(
                    "UPDATE analysis_queue SET status = 'completed', completed_date = ?, updated_at = ? WHERE id = ?",
                    (today, now_iso, queue_id),
                )
                return {"queue_id": queue_id, "work_id": work_id, "status": "preserved_manual"}

            qrow = conn.execute("SELECT attempts, max_attempts FROM analysis_queue WHERE id = ?", (queue_id,)).fetchone()
            attempts = (int(qrow["attempts"]) + 1) if qrow else 1

            if extracted is not None:
                conn.execute(
                    "INSERT INTO transcripts(work_id, status, source, content, language, duration_sec, error_message, created_at, updated_at) "
                    "VALUES (?, 'completed', ?, ?, ?, ?, NULL, ?, ?) "
                    "ON CONFLICT(work_id) DO UPDATE SET "
                    "    status = 'completed', source = excluded.source, content = excluded.content, "
                    "    language = excluded.language, duration_sec = excluded.duration_sec, "
                    "    error_message = NULL, updated_at = excluded.updated_at",
                    (
                        work_id,
                        extracted.source,
                        extracted.content,
                        extracted.language,
                        extracted.duration_sec,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    "UPDATE analysis_queue SET status = 'completed', attempts = ?, completed_date = ?, "
                    "last_error = NULL, updated_at = ? WHERE id = ?",
                    (attempts, today, now_iso, queue_id),
                )
                return {"queue_id": queue_id, "work_id": work_id, "status": "completed", "source": extracted.source}

            if skipped_reason is not None:
                conn.execute(
                    "INSERT INTO transcripts(work_id, status, source, content, error_message, created_at, updated_at) "
                    "VALUES (?, 'skipped_unconfigured', 'none', NULL, ?, ?, ?) "
                    "ON CONFLICT(work_id) DO UPDATE SET "
                    "    status = 'skipped_unconfigured', error_message = excluded.error_message, updated_at = excluded.updated_at",
                    (work_id, skipped_reason, now_iso, now_iso),
                )
                conn.execute(
                    "UPDATE analysis_queue SET status = 'completed', attempts = ?, completed_date = ?, "
                    "last_error = ?, updated_at = ? WHERE id = ?",
                    (attempts, today, skipped_reason, now_iso, queue_id),
                )
                return {"queue_id": queue_id, "work_id": work_id, "status": "skipped_unconfigured"}

            redacted_err = self._redactor.redact_text(error_message or "transcript_extraction_failed")
            conn.execute(
                "INSERT INTO transcripts(work_id, status, source, content, error_message, created_at, updated_at) "
                "VALUES (?, 'failed', 'none', NULL, ?, ?, ?) "
                "ON CONFLICT(work_id) DO UPDATE SET "
                "    status = 'failed', error_message = excluded.error_message, updated_at = excluded.updated_at",
                (work_id, redacted_err, now_iso, now_iso),
            )
            conn.execute(
                "UPDATE analysis_queue SET status = 'failed', attempts = ?, last_error = ?, updated_at = ? WHERE id = ?",
                (attempts, redacted_err, now_iso, queue_id),
            )
            return {"queue_id": queue_id, "work_id": work_id, "status": "failed", "error": redacted_err}

    def drain_runnable_queue(self, max_tasks: int = 50) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for _ in range(max_tasks):
            res = self.process_one_task()
            if res is None:
                break
            results.append(res)
        return results
