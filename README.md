# Viral Radar · 跨平台自媒体爆款监控观测站

单用户个人自媒体跨平台（抖音 / 小红书 / YouTube）对标监控、三信号动态基线爆款评分、两级控费 AI 归因拆解与可复用选题 SOP 模式库系统。

---

## 1. 核心架构与特性

- **精确 10 表 SQLite WAL 单写协调存储**：无重型中间件依赖（无 PostgreSQL / Redis / Celery），同线程 `RLock + BEGIN IMMEDIATE` 短事务配合 `WAL`（`busy_timeout=5000`），通过 `is_demo` 复合唯一键从物理层隔离演示数据与真实生产基线，内置研究资产无损保护（`is_protected_asset`）。
- **三信号动态基线评分与证据冻结（`scorer.py`）**：
  - 单一确定性核心指标单位（抖音 `likes`、小红书 `likes_plus_collects`、YouTube 默认 `views` 可切换 `likes`，拒绝同窗口混合单位污染）；
  - 同域同口径最近 `20` 条作品滚动中位数基线（下界 `1.0`）计算相对倍数 `R`、赞粉比 `M`（零粉丝防伪破圈强制 `M=0.0`）与 `S/A/B/C` 四层 `M_base`，首次有效评级永久冻结证据快照。
- **L1 快评硬上限持久化预扣账本（`$0.50/天`）**：
  - 每次外部付费请求发出前先于 SQLite `COMMIT` 最坏字节级 BPE 费用上界（`pico_usd` `$10^{-12}$` `ROUND_CEILING` 定点记账）；
  - 崩溃重启时未确认预扣转为 `unconfirmed_settled` 不回滚；跨午夜结算按 `(reservation_date, reservation_id)` 幂等归账（费用归属预扣日、成功条数归属完成日）；
  - 从历史备份恢复后自动触发当日付费 L1 保护冻结（`reconciliation_hold`）至下一 `Asia/Shanghai 00:00` 自动恢复，100% 杜绝超支；
  - 严格校验恰好 6 字段 JSON Schema（`extra="forbid", strict=True`）并标注 `"长青" | "时效"`。
- **L2 深度拆解通用 Worker API 与本地参考 Worker**：
  - Bearer Token 鉴权，前置证据终态汇聚（含纯图文 `not_applicable` 与降级空 `pending` 逐字稿自动清理），颁发唯一 `lease_token`，写入时实时强制校验 `now <= lease_expires_at`（过期返 `409` 零写入），已完成同令牌重放幂等返 `200`。
- **双通道逐字稿提取与人工稿最高优先级保护**：
  - 抖音/小红书（去水印安全下载 + 阿里云百炼 `Paraformer-v2`）、YouTube（非 Shell 参数数组 `yt-dlp` + Whisper），纯图文直达 `not_applicable`；人工粘贴保存（`source='manual'`）具备最高防覆盖优先级。
- **出站媒体安全网关与 WebP 封面代理（`SafeMediaFetcher`）**：
  - 每跳独立 `HopPinnedNetworkBackend`，强制 `ip.is_global == True` 公网单播白名单（拦截环回、私网、云元数据与 `100.64.0.0/10` CGNAT），共享 `8s` 总截止时间与 `10MiB / 25MP` 解码上限，支持抖音 `HEIC` 自动转码本地 WebP 缓存。
- **Vue 3 + Tailwind CSS v4 克制型观测站（8 页面）**：
  - 左侧深色可折叠导航 + 右侧浅灰白工作区，**仅爆款分级着饱和色**（`T3 现象级` 红、`T2 爆款` 橙、`T1 小爆` 琥珀，其余中性灰），涵盖 `Dashboard`、`Boom Feed`、`Work Detail`、`Creators`、`Creator Detail`、`SOP Library`、`Settings`、`API Docs`。

---

## 2. 本机快速启动（无需任何外部 API Key 即可体验完整闭环）

### 2.1 启动后端（Python 3.12 + `uv`）

```bash
# 安装后端依赖
uv sync --project backend --python 3.12 --dev

# 启动本机开发后端（默认监听 127.0.0.1:8000，auto 模式无 Key 自动启用演示安全降级）
DATA_DIR=./data WORKER_API_TOKEN=dev_local_worker_token \
uv run --project backend --python 3.12 uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

### 2.2 启动前端（Node.js 20+）

```bash
cd frontend
npm install
npm run dev
```

浏览器访问 `http://127.0.0.1:5173`，点击仪表盘「**一键加载演示数据**」即可立即浏览三平台爆款流、冻结评分快照、L1/L2 归因与长青 SOP 模式库。

---

## 3. 本机 OpenCLI 零成本同步脚本（`scripts/opencli_sync.py`）

零第三方依赖（纯 Python 标准库）CLI 桥接脚本，对接本机 [`jackwener/OpenCLI`](https://github.com/jackwener/OpenCLI) 的标准 JSON 输出（`{ "ok": true, "data": ... }`），标准化解析后通过 `Authorization: Bearer <WORKER_API_TOKEN>` 推送至后端 `/api/v1/sync/creators`、`/api/v1/sync/works` 与 `/api/v1/sync/transcripts`。

- 全程强制 `shell=False` 参数数组调用并校验平台 ID 格式；
- 自动识别小红书等平台的未登录/滑块验证码风控响应并以退出码 `3` 安全中止，绝不写入脏数据；
- 全输出面自动脱敏 `WORKER_API_TOKEN`。

```bash
# 1. 单个抖音创作者同步预览（--dry-run 仅打印标准化 Payload，不发 HTTP 请求）
python3 scripts/opencli_sync.py \
  --platform douyin \
  --creator-id MS4wLjABAAAA_your_sec_uid \
  --fetch-profile \
  --dry-run

# 2. 单个小红书创作者同步入库
WORKER_API_TOKEN=dev_local_worker_token \
python3 scripts/opencli_sync.py \
  --platform xhs \
  --creator-id 65f00a1b2c3d4e \
  --server http://127.0.0.1:8000

# 3. 单个 YouTube 频道同步（附带拉取单视频精准点赞/发布时间与字幕逐字稿）
WORKER_API_TOKEN=dev_local_worker_token \
python3 scripts/opencli_sync.py \
  --platform youtube \
  --creator-id UC_your_channel_id \
  --fetch-video-details \
  --fetch-transcript \
  --server http://127.0.0.1:8000

# 4. 使用离线 OpenCLI JSON 样本测试（无需本机安装 Chrome 或 opencli）
WORKER_API_TOKEN=dev_local_worker_token \
python3 scripts/opencli_sync.py \
  --fixture /path/to/opencli_sample.json \
  --server http://127.0.0.1:8000
```

`--config creators.json` 批量配置文件示例：
```json
{
  "creators": [
    { "platform": "douyin", "creator_id": "MS4wLjABAAAA_xxx", "name": "抖音对标号" },
    { "platform": "xhs", "creator_id": "65f00a1b2c3d4e", "name": "小红书对标号" },
    { "platform": "youtube", "creator_id": "UC_xxx", "name": "YouTube对标频道" }
  ]
}
```

---

## 4. 本地参考 L2 深度拆解 Worker（`scripts/l2_worker.py`）

```bash
# 离线确定性 Mock 拆解并自动沉淀 SOP
WORKER_API_TOKEN=dev_local_worker_token \
python3 scripts/l2_worker.py --api-base http://127.0.0.1:8000 --mode mock --limit 5 --auto-create-sop

# 对接任意 OpenAI 兼容模型执行真实 L2 五维深度拆解
WORKER_API_TOKEN=dev_local_worker_token \
L2_LLM_API_KEY=sk-... \
L2_LLM_BASE_URL=https://api.openai.com/v1 \
L2_LLM_MODEL=gpt-4o \
python3 scripts/l2_worker.py --api-base http://127.0.0.1:8000 --mode api --limit 5 --auto-create-sop
```

每日 `05:15`（`Asia/Shanghai`）定时任务模板位于：
- Linux `cron`：`deploy/cron/l2_worker.cron`
- macOS `launchd`：`deploy/launchd/com.viralradar.l2worker.plist`

---

## 5. Docker Compose 三模式端口隔离生产部署

先复制 `.env.example` 为 `.env`，以**单引号字面量**填写 `BASIC_AUTH_HASH='$2a$14$...'`（可通过 `docker run --rm caddy:2.9-alpine caddy hash-password --plaintext '你的密码'` 生成；务必用单引号包裹以防 Docker Compose 对 `$` 做变量插值）与 `WORKER_API_TOKEN`。所有模式下 **`backend` 容器均仅内部 `expose: ["8000"]`，不在宿主机暴露任何端口**。

1. **模式 A · 默认本地/内网内部 CA HTTPS（仅发布 `8443:443`）**：
   ```bash
   docker compose -f docker-compose.base.yml -f docker-compose.yml up -d --build
   # 或直接运行：docker compose up -d --build
   ```
2. **模式 B · 公网域名自动 Let's Encrypt ACME HTTPS（仅发布 `80:80` 与 `443:443`，不残留 `8443`）**：
   ```bash
   SITE_ADDRESS=radar.yourdomain.com \
   docker compose -f docker-compose.base.yml -f docker-compose.acme.yml up -d --build
   ```
3. **模式 C · 可信上游 TLS 网关仅本机环回 HTTP（仅发布 `127.0.0.1:8080:80`，不残留 `443/8443`）**：
   ```bash
   docker compose -f docker-compose.base.yml -f docker-compose.upstream-tls.yml up -d --build
   ```

### 在线热备与恢复保护（`scripts/backup.sh`）
- `backup` 容器每日 `04:30`（`Asia/Shanghai`）调用 `sqlite3 .backup` 在线生成一致性备份，经 `PRAGMA integrity_check` 与 `backup_restore_guard` 哨兵写入回读强校验后原子转正，并按秒级精度清理早于 `14` 天的旧快照。
- 具备 Docker 的环境可运行 `/bin/sh scripts/verify_docker_ac16.sh` 完成三容器 HTTPS 握手、四通道鉴权与容器销毁重建持久化的全自动验收。

---

## 6. 自动化测试命令

```bash
# 后端全量测试（覆盖 AC-1 ~ AC-18、4 项 Gate 2 补丁、opencli_sync 与 10,000 作品压测）
uv run --project backend --python 3.12 pytest backend/tests -v

# PRD §6 独立真实进程性能与内存基线验收（默认 600s 10分钟驻留，可通过 --soak-seconds 调整时长）
uv run --project backend --python 3.12 python scripts/verify_perf_baseline.py --soak-seconds 600

# 前端类型检查、组件单测与生产构建
cd frontend && npm run typecheck && npm run test -- --run && npm run build
```
