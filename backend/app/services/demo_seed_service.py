from __future__ import annotations

import json
from typing import Any

from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.clock import Clock
from app.core.config import AppConfig
from app.core.safe_media import cleanup_work_cover_files
from app.db.sqlite import SQLiteCoordinator
from app.services.ingestion_service import IngestionService
from app.services.sop_service import create_sop_in_tx


DEMO_CREATORS_SEED: list[dict[str, Any]] = [
    {
        "platform": "douyin",
        "platform_id": "demo_dy_ai_lab",
        "name": "深海AI效率实验室",
        "followers": 42000,
        "posts": [
            {"id": "dy_d_101", "title": "用本地模型整理会议纪要的3个小技巧", "create_time": 1733500100, "likes": 320, "comments": 24, "collects": 110, "shares": 18, "content_type": "视频", "work_url": "https://www.douyin.com/video/738000101"},
            {"id": "dy_d_102", "title": "今天测了一下新版语音转文字，准确率对比", "create_time": 1733520100, "likes": 360, "comments": 31, "collects": 140, "shares": 22, "content_type": "视频", "work_url": "https://www.douyin.com/video/738000102"},
            {"id": "dy_d_103", "title": "知识库搭建最容易踩的坑：只收藏不归档", "create_time": 1733540100, "likes": 340, "comments": 19, "collects": 150, "shares": 15, "content_type": "视频", "work_url": "https://www.douyin.com/video/738000103"},
            {"id": "dy_d_104", "title": "周日复盘：我是怎么把选题时间压缩到20分钟的", "create_time": 1733560100, "likes": 350, "comments": 28, "collects": 135, "shares": 20, "content_type": "视频", "work_url": "https://www.douyin.com/video/738000104"},
            {"id": "dy_d_105_t3", "title": "别再手刷100个对标账号了！这套三信号公式帮我抓出真正的黑马选题", "create_time": 1733620100, "likes": 21500, "comments": 1240, "collects": 16800, "shares": 4300, "content_type": "视频", "work_url": "https://www.douyin.com/video/738000105"},
            {"id": "dy_d_106_t1", "title": "长青选题 vs 时效热点：自媒体半年不枯竭的排期比例", "create_time": 1733640100, "likes": 6800, "comments": 310, "collects": 4200, "shares": 890, "content_type": "视频", "work_url": "https://www.douyin.com/video/738000106"},
        ],
    },
    {
        "platform": "xhs",
        "platform_id": "demo_xhs_note_craft",
        "name": "霖贝塔AIGC笔记",
        "followers": 15000,
        "posts": [
            {"id": "xhs_d_201", "title": "本周常用的5个排版检查项", "create_time": 1733505000, "likes": 120, "comments": 14, "collects": 80, "shares": 9, "content_type": "图文", "work_url": "https://www.xiaohongshu.com/explore/66a000201"},
            {"id": "xhs_d_202", "title": "提示词太长反而效果差？删掉这三句话试试", "create_time": 1733525000, "likes": 140, "comments": 18, "collects": 70, "shares": 11, "content_type": "图文", "work_url": "https://www.xiaohongshu.com/explore/66a000202"},
            {"id": "xhs_d_203", "title": "阅读工作流简化版：只留两个文件夹", "create_time": 1733545000, "likes": 110, "comments": 12, "collects": 90, "shares": 8, "content_type": "图文", "work_url": "https://www.xiaohongshu.com/explore/66a000203"},
            {"id": "xhs_d_204", "title": "把复杂概念讲清楚的一页纸框架", "create_time": 1733565000, "likes": 130, "comments": 16, "collects": 75, "shares": 10, "content_type": "图文", "work_url": "https://www.xiaohongshu.com/explore/66a000204"},
            {"id": "xhs_d_205_t3", "title": "给所有想用好AI的人最重要的建议：先建评判标准，再谈自动化", "create_time": 1733630000, "likes": 15200, "comments": 304, "collects": 19800, "shares": 2210, "content_type": "图文", "work_url": "https://www.xiaohongshu.com/explore/66a000205"},
            {"id": "xhs_d_206_lq", "title": "抽奖送键盘！评论区扣1即可参与", "create_time": 1733645000, "likes": 800, "comments": 1900, "collects": 40, "shares": 15, "content_type": "图文", "work_url": "https://www.xiaohongshu.com/explore/66a000206"},
        ],
    },
    {
        "platform": "youtube",
        "platform_id": "UC_demo_indie_builder",
        "name": "IndieBuilder Studio",
        "followers": 28000,
        "posts": [
            {"id": "yt_d_301", "title": "SQLite WAL Concurrency Tuning in 8 Minutes", "create_time": 1733510000, "likes": 210, "comments": 29, "collects": 0, "shares": 14, "views": 3200, "content_type": "视频", "work_url": "https://www.youtube.com/watch?v=yt_d_301"},
            {"id": "yt_d_302", "title": "Why Personal Tools Rarely Need Microservices", "create_time": 1733530000, "likes": 240, "comments": 35, "collects": 0, "shares": 19, "views": 3500, "content_type": "视频", "work_url": "https://www.youtube.com/watch?v=yt_d_302"},
            {"id": "yt_d_303", "title": "Caddy Reverse Proxy & Local HTTPS Setup", "create_time": 1733550000, "likes": 195, "comments": 21, "collects": 0, "shares": 12, "views": 3100, "content_type": "视频", "work_url": "https://www.youtube.com/watch?v=yt_d_303"},
            {"id": "yt_d_304", "title": "Cost-Capped LLM Pipelines with Write-Ahead Budgets", "create_time": 1733570000, "likes": 230, "comments": 27, "collects": 0, "shares": 16, "views": 3400, "content_type": "视频", "work_url": "https://www.youtube.com/watch?v=yt_d_304"},
            {"id": "yt_d_305_t2", "title": "How I Built a $0.50/Day Viral Content Radar with FastAPI & SQLite", "create_time": 1733635000, "likes": 7200, "comments": 540, "collects": 0, "shares": 910, "views": 22800, "content_type": "视频", "work_url": "https://www.youtube.com/watch?v=yt_d_305_t2"},
        ],
    },
]


class DemoSeedService:
    """Idempotent demo dataset manager (`is_demo = 1`) with research asset preservation (`is_protected_asset = 1`)."""

    def __init__(
        self,
        db: SQLiteCoordinator,
        config: AppConfig,
        clock: Clock,
        ingestion_service: IngestionService,
    ) -> None:
        self._db = db
        self._config = config
        self._clock = clock
        self._ingestion = ingestion_service

    def load_demo_data(self) -> dict[str, Any]:
        """Idempotently load/refresh `is_demo = 1` dataset without touching `is_demo = 0` or `is_protected_asset = 1` records."""
        seed_obs = "2026-12-08T20:00:00.000000+08:00"
        with self._db.read_connection() as conn:
            protected_demo_wids = {
                str(r["platform_work_id"])
                for r in conn.execute(
                    "SELECT platform_work_id FROM works WHERE is_demo = 1 AND is_protected_asset = 1"
                ).fetchall()
            }

        creators_loaded = 0
        works_upserted = 0
        for cseed in DEMO_CREATORS_SEED:
            posts = [
                StandardizedPost(**p)
                for p in cseed["posts"]
                if p["id"] not in protected_demo_wids
            ]
            res = self._ingestion.ingest_creator_batch(
                is_demo=1,
                platform=cseed["platform"],
                platform_id=cseed["platform_id"],
                account=StandardizedAccount(name=cseed["name"], followers=cseed["followers"]),
                posts=posts,
                batch_observed_at=seed_obs,
            )
            creators_loaded += 1
            works_upserted += int(res["works_upserted"])

        # Populate deterministic demo L1/L2 analyses, transcripts & demo SOPs so all 8 pages work immediately
        now_iso = self._clock.now_shanghai_iso()
        today = self._clock.today_shanghai_str()
        sops_seeded = 0

        with self._db.write_transaction() as conn:
            demo_booms = conn.execute(
                "SELECT * FROM works WHERE is_demo = 1 AND is_protected_asset = 0 AND grade IN ('T3', 'T2', 'T1') ORDER BY id ASC"
            ).fetchall()

            for w in demo_booms:
                wid = int(w["id"])
                grade = str(w["grade"])
                title = str(w["title"])
                ctype = str(w["content_type"])

                # Seed L1 analysis
                l1_json = {
                    "summary": f"该作品以强烈反常识视角切入（R={w['r_value']}x，M={w['m_value']}），精准命中创作者普遍效率焦虑，引发高比例收藏。",
                    "factors": [
                        "标题数字与痛点反差强烈，前3秒注意力抓手明确",
                        "给出可量化的评判公式而非空泛鸡汤，收藏价值高",
                        "评论区话题延展性强，带动算法二次推流破圈",
                    ],
                    "confidence": 0.92,
                    "caveats": ["缺乏平台私域转发与完播曲线后台数据，建议结合逐字稿复用结构"],
                    "life": "长青",
                    "life_reason": "围绕底层工作流与选题方法论展开，不受短期新闻时效限制，可长期反复改编。",
                }
                conn.execute(
                    "INSERT INTO analyses(work_id, level, result_json, life, confidence, model_name, source, created_at, updated_at) "
                    "VALUES (?, 'L1', ?, '长青', 0.92, 'mock-l1', 'mock', ?, ?) "
                    "ON CONFLICT(work_id, level) DO NOTHING",
                    (wid, json.dumps(l1_json, ensure_ascii=False), now_iso, now_iso),
                )
                conn.execute(
                    "UPDATE analysis_queue SET status = 'completed', completed_date = ?, updated_at = ? "
                    "WHERE work_id = ? AND task_type = 'L1' AND status = 'pending'",
                    (today, now_iso, wid),
                )

                # Seed transcript for demo video booms (skip if manual transcript exists)
                if ctype == "视频":
                    tr_row = conn.execute("SELECT id, source, status FROM transcripts WHERE work_id = ?", (wid,)).fetchone()
                    demo_script = (
                        f"【00:00 痛点破题】你是不是每天花两小时刷对标账号，最后还是不知道拍什么？（{title[:22]}）\n"
                        "【00:12 核心方法】真正有效的监控只看三个信号：第一看相对自身中位数的R倍数，第二看赞粉比M值剔除伪爆款，第三按体量分层设定门槛。\n"
                        "【00:42 落地清单】把这套标准固化下来，每天只花10分钟拆解真正值得复用的长青结构。"
                    )
                    if not tr_row:
                        conn.execute(
                            "INSERT INTO transcripts(work_id, status, source, content, language, duration_sec, created_at, updated_at) "
                            "VALUES (?, 'completed', 'mock', ?, 'zh', 62.0, ?, ?)",
                            (wid, demo_script, now_iso, now_iso),
                        )
                    elif tr_row["source"] != "manual" and tr_row["status"] != "completed":
                        conn.execute(
                            "UPDATE transcripts SET status = 'completed', source = 'mock', content = ?, duration_sec = 62.0, updated_at = ? WHERE id = ?",
                            (demo_script, now_iso, tr_row["id"]),
                        )
                    conn.execute(
                        "UPDATE analysis_queue SET status = 'completed', completed_date = ?, updated_at = ? "
                        "WHERE work_id = ? AND task_type = 'transcript' AND status = 'pending'",
                        (today, now_iso, wid),
                    )

                # Seed L2 deep analysis & 1 demo SOP for T3 demo works
                if grade == "T3":
                    l2_doc = {
                        "hook": "否定低效惯性动作（「别再手刷100个账号了」）+ 抛出量化替代武器（「三信号公式」）",
                        "structure": "1. 戳破常见误区（0-8s） -> 2. 拆解三信号底层逻辑与反例对比（8-38s） -> 3. 展示极简落地界面与复利收益（38-60s）",
                        "triggers": ["认知反差", "效率焦虑缓解", "工具化确定性清单"],
                        "replicable_elements": [
                            "开场『别再做X了，用这套Y直接解决Z』句式",
                            "将主观经验浓缩为 3 个带命名指标的判断框架",
                            "结尾提供一眼能看懂的红/橙/灰分级行动指南",
                        ],
                        "non_replicable_context": "作者过往在效率工具垂类积累的专业背书与真实运行截图素材",
                        "verdict_summary": "典型的『反常识纠偏 + 结构化框架交付』长青爆款模板，极适合跨平台迁移改写。",
                    }
                    conn.execute(
                        "INSERT INTO analyses(work_id, level, result_json, life, confidence, model_name, source, created_at, updated_at) "
                        "VALUES (?, 'L2', ?, '长青', 0.94, 'demo-seed-l2', 'mock', ?, ?) "
                        "ON CONFLICT(work_id, level) DO NOTHING",
                        (wid, json.dumps(l2_doc, ensure_ascii=False), now_iso, now_iso),
                    )
                    l2_arow = conn.execute(
                        "SELECT id FROM analyses WHERE work_id = ? AND level = 'L2'",
                        (wid,),
                    ).fetchone()
                    if l2_arow:
                        aid = int(l2_arow["id"])
                        existing_sop = conn.execute(
                            "SELECT id FROM sop_patterns WHERE source_analysis_id = ?",
                            (aid,),
                        ).fetchone()
                        if not existing_sop:
                            create_sop_in_tx(
                                conn,
                                now_iso,
                                is_demo=1,
                                title=f"反常识纠偏 + 三步量化框架（{w['platform'].upper()} 长青模板）",
                                category="方法论拆解",
                                platforms=[str(w["platform"])],
                                life="长青",
                                hook_formula="别再[低效习惯动作]了！先建[核心标准]，再用这套[N步公式]解决[目标结果]",
                                structure_template="误区痛点点名 -> 新旧方法对比锚点 -> 3个可验证指标/步骤 -> 最小行动闭环",
                                triggers=["认知反差", "高收藏框架感", "去伪存真"],
                                checklist=[
                                    "标题是否直接点出了目标受众正在浪费时间的具体动作？",
                                    "核心干货是否被收敛成了 2-4 个有清晰命名的步骤？",
                                    "是否剔除了时效性新闻词汇以保证跨月长青复用？",
                                ],
                                anti_patterns="避免空谈大道理而不给具体判断阈值或正反案例",
                                notes="内置演示沉淀模式，可直接复制到同垂类选题中使用。",
                                primary_work_id=wid,
                                source_analysis_id=aid,
                                mark_work_protected=False,
                            )
                            sops_seeded += 1
                    conn.execute(
                        "UPDATE analysis_queue SET status = 'completed', completed_date = ?, updated_at = ? "
                        "WHERE work_id = ? AND task_type = 'L2' AND status = 'pending'",
                        (today, now_iso, wid),
                    )

        return {
            "status": "loaded",
            "demo_creators": creators_loaded,
            "demo_works_upserted": works_upserted,
            "demo_sops_created": sops_seeded,
        }

    def get_clear_demo_preview(self) -> dict[str, int]:
        with self._db.read_connection() as conn:
            c_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM creators WHERE is_demo = 1").fetchone()["cnt"]
            w_del = conn.execute(
                "SELECT COUNT(*) AS cnt FROM works WHERE is_demo = 1 AND is_protected_asset = 0"
            ).fetchone()["cnt"]
            w_keep = conn.execute(
                "SELECT COUNT(*) AS cnt FROM works WHERE is_demo = 1 AND is_protected_asset = 1"
            ).fetchone()["cnt"]
            s_del = conn.execute("SELECT COUNT(*) AS cnt FROM sop_patterns WHERE is_demo = 1").fetchone()["cnt"]
            return {
                "demo_creators_to_delete": int(c_cnt),
                "demo_works_to_delete": int(w_del),
                "protected_demo_works_to_preserve": int(w_keep),
                "demo_sops_to_delete": int(s_del),
            }

    def clear_demo_data(self) -> dict[str, int]:
        """Remove `is_demo = 1` demo records while detaching and preserving `is_protected_asset = 1` works
        (e.g. demo works where the user saved a manual transcript or linked a real `is_demo = 0` SOP).
        Never touches `is_demo = 0` records.
        """
        now_iso = self._clock.now_shanghai_iso()
        deleted_work_ids: list[int] = []

        with self._db.write_transaction() as conn:
            # Also auto-protect any demo work currently referenced by a real (is_demo=0) SOP or manual transcript
            conn.execute(
                "UPDATE works SET is_protected_asset = 1, updated_at = ? "
                "WHERE is_demo = 1 AND ("
                "    EXISTS (SELECT 1 FROM transcripts t WHERE t.work_id = works.id AND t.source = 'manual') "
                "    OR EXISTS (SELECT 1 FROM sop_patterns s WHERE s.is_demo = 0 AND s.primary_work_id = works.id)"
                ")",
                (now_iso,),
            )

            # Detach protected demo works from demo creators before deleting demo creators
            conn.execute(
                "UPDATE works SET creator_id = NULL, updated_at = ? WHERE is_demo = 1 AND is_protected_asset = 1",
                (now_iso,),
            )

            del_sops = conn.execute("DELETE FROM sop_patterns WHERE is_demo = 1").rowcount

            rows_to_del = conn.execute(
                "SELECT id FROM works WHERE is_demo = 1 AND is_protected_asset = 0"
            ).fetchall()
            deleted_work_ids = [int(r["id"]) for r in rows_to_del]

            del_works = conn.execute(
                "DELETE FROM works WHERE is_demo = 1 AND is_protected_asset = 0"
            ).rowcount
            del_creators = conn.execute("DELETE FROM creators WHERE is_demo = 1").rowcount
            conn.execute("DELETE FROM scan_log WHERE is_demo_domain = 1")
            # [R3-P1-03]: Atomically purge demo-domain batch checkpoints (`batch_meta:1:*`) so explicit
            # re-import of the same demo batch after demo clear inserts works normally (keeping `batch_meta:0:*` untouched)
            conn.execute("DELETE FROM app_settings WHERE key LIKE 'batch_meta:1:%'")
            kept_works = conn.execute(
                "SELECT COUNT(*) AS cnt FROM works WHERE is_demo = 1 AND is_protected_asset = 1"
            ).fetchone()["cnt"]

        cleanup_work_cover_files(self._config.covers_dir, deleted_work_ids)
        return {
            "deleted_demo_creators": max(0, int(del_creators)),
            "deleted_demo_works": max(0, int(del_works)),
            "deleted_demo_sops": max(0, int(del_sops)),
            "preserved_protected_works": int(kept_works),
        }
