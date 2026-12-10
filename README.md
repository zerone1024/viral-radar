# Viral Radar · 跨平台自媒体爆款监控观测站

> 一套轻量、自托管的个人自媒体爆款监控与选题沉淀系统：自动盯紧 **抖音 / 小红书 / YouTube** 对标创作者，用 **三信号动态基线算法（R / M / Tier）+ 证据冻结** 量化识别真爆款，通过 **DeepSeek L1 控费快评 + L2 五维深度拆解** 自动归因，并把可复用爆款结构沉淀进你的 **SOP 模式库**。

![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?style=flat-square)
![Vue 3](https://img.shields.io/badge/Vue_3-Tailwind_CSS_v4-42B883?style=flat-square)
![SQLite WAL](https://img.shields.io/badge/SQLite-WAL_10_Tables-003B57?style=flat-square)
![License: MIT](https://img.shields.io/badge/License-MIT-black?style=flat-square)

---

## 为什么做 Viral Radar？

手动刷对标账号有三个痛点：
1. **覆盖不了**：个人最多靠记忆刷十几个号，上百个优质同行根本盯不过来；
2. **标准模糊**：100 万粉大号拿 1 万赞很普通，1 万粉小号拿 1 万赞却是现象级破圈——凭体感极易误判；
3. **拆完就忘**：刷到的爆款链接散落在收藏夹里，下次选题时无法变成结构化弹药。

Viral Radar 用单机零重型中间件架构（**FastAPI + SQLite WAL 10 表 + Vue 3**，无需 PostgreSQL / Redis / Celery）把整条「**采集 → 量化判爆 → 控费 AI 归因 → SOP 沉淀**」流水线彻底跑通。

---

## 核心特性

### 1. 双轨多平台采集（付费托管 + 零成本本机同步）
- **TikHub API 主采集器**（支持抖音 / 小红书 / YouTube，零账号封号风险）：
  - **抖音智能解析**：直接填写手机上看到的**抖音号（`unique_id`）**、**手机分享短链（`v.douyin.com/...`）**、**网页主页链接**或 **`sec_uid`**，后端自动换取 `sec_uid` 并补全真实昵称与粉丝数；
  - 内置 APScheduler 错峰定时扫描（默认 `20:00` 抖音 / `20:10` 小红书 / `20:20` YouTube，`Asia/Shanghai`）+ SQLite 单消费者队列。
- **OpenCLI 零成本本机同步脚本（`scripts/opencli_sync.py`）**：
  - 零第三方依赖（Python 标准库），对接 [`jackwener/OpenCLI`](https://github.com/jackwener/OpenCLI)，复用本机已登录 Chrome 同步三平台数据及 YouTube 字幕至 `/api/v1/sync/*`；内置故障断点续推与风控检测。
- **无 Key 开箱可体验**：内置物理分域隔离（`is_demo`）的一键演示数据集，不填任何 API Key 即可体验完整 8 页面交互。

### 2. 三信号爆款评分引擎 & 证据冻结（`scorer.py`）
- **信号一 `R` 值（账号内相对倍数）**：`当前核心指标 / 同口径最近 20 条中位数`（下界 `1.0` 防除零；抖音看点赞，小红书看点赞+收藏，YouTube 默认看播放量且可在设置中切换点赞）；
- **信号二 `M` 值（破圈校验）**：`点赞数 / 粉丝数`（过滤“基线极低的垃圾爆款”，零粉丝防伪破圈强制 `M = 0.0`）；
- **信号三 `Tier`（粉丝体量层）**：`C`（`<1w`, `0.30`）/ `B`（`<10w`, `0.15`）/ `A`（`<100w`, `0.08`）/ `S`（`>=100w`, `0.04`）；
- **五档分级**：`T3 现象级`（`R>=8 & M>=3*M_base`）、`T2 爆款`（`R>=4 & M>=1.5*M_base`）、`T1 小爆`（`R>=2 & M>=1*M_base`）、`low_quality 低质爆款`、`ordinary 普通`；
- **证据冻结**：首次有效评级永久冻结当时基线、粉丝快照与中位数样本，彻底杜绝后续大盘涨跌导致的回溯偏差。

### 3. 两级控费 AI 分析管线 + SOP 模式库
- **L1 快评（DeepSeek / OpenAI 兼容）**：
  - 严格 6 字段 JSON Schema 输出（摘要、1–4 个爆款因素、置信度、注意事项、`时效 / 长青` 生命周期标签与理由）；
  - **两阶段持久化预扣账本（默认 `$0.50/天` 硬上限）**：发请求前先落盘预扣最坏费用上界（`10^-12 USD` 向上取整），崩溃重启保账不超支，从旧备份恢复当日自动冻结至次日零点。
- **L2 五维深度拆解 + 自动沉淀 SOP**：
  - 拆解**开头钩子、内容结构、受众触发点、可复制要素、不可复制上下文**，自动提炼可复用模板写入 **SOP 模式库**（支持来源作品无损回跳与资产保护）；
  - 支持两种运行方式：**本机内置自动执行**（`L2_INLINE_AUTO_RUN=true`，网页点击几秒直出结果）或 **外部 Worker API 模式**（Bearer Token 鉴权 + 租约防重 + `scripts/l2_worker.py` + 每日 `05:15` 定时模板）。

### 4. 逐字稿提取 & 防破图封面代理
- **跨平台逐字稿管线（Windows / macOS / Linux / Docker 全面支持）**：
  - **TikHub 无水印直链 + Whisper 三后端自动路由**：复用 `TIKHUB_API_KEY` 直接获取抖音/小红书无水印视频流，按平台自由搭配：
    1. **macOS Apple Silicon 本机免费**：`MLX_WHISPER_BIN=mlx_whisper` + `ffmpeg`（5 分钟中文视频约 20 秒出稿）；
    2. **Windows / Linux / Intel Mac 本机免费**：`WHISPER_CLI_BIN=whisper`（`openai-whisper`，支持 NVIDIA CUDA / CPU）+ `ffmpeg`；
    3. **全平台 / Docker 零显卡云端 API**：`WHISPER_API_KEY` 直连 OpenAI / Groq / 硅基流动等兼容 `/audio/transcriptions` 接口（免装 `ffmpeg` 亦可工作）；
  - **传统云端方案**：支持去水印直链 + 阿里云百炼 Paraformer-v2、YouTube `yt-dlp` + Whisper；
  - 纯图文直达 `not_applicable` 不阻塞 L2；支持前端手动粘贴保存（最高优先级，绝不被后台 ASR 覆盖）。
- **封面图 WebP 服务端代理（`SafeMediaFetcher`）**：自动下载并转码抖音 `HEIC` / JPEG / PNG 为本地 WebP 缓存，内置每跳独立公网 IP 绑定防 SSRF（支持 `ALLOW_FAKE_IP_PROXY=true` 兼容 Clash/Surge TUN 模式）。

### 5. 克制型前端观测站（Vue 3 + Tailwind CSS v4 · 8 页面）
左侧深色导航 + 右侧浅灰白工作区，**仅爆款分级着饱和色**（`T3 红` / `T2 橙` / `T1 琥珀`，其余全退中性灰）：
`Dashboard` · `Boom Feed` · `Work Detail` · `Creators` · `Creator Detail` · `SOP Library` · `Settings` · `API Docs`

---

## 系统架构

```mermaid
flowchart LR
    subgraph Sources["采集来源"]
        TH["TikHub API<br/>抖音/小红书/YouTube"]
        OC["OpenCLI 本机同步<br/>scripts/opencli_sync.py"]
    end

    subgraph Backend["FastAPI 单进程后端 + APScheduler"]
        ING["两阶段批量入库 &<br/>三信号评分 + 证据冻结"]
        DB[("SQLite WAL<br/>精确 10 张业务表")]
        L1["L1 快评 Worker<br/>$0.50/天 硬上限预扣"]
        ASR["逐字稿 Worker<br/>Paraformer / Whisper"]
        L2["L2 Worker API /<br/>可选内置 DeepSeek 执行"]
        IMG["SafeMediaFetcher<br/>HEIC → WebP 本地缓存"]
    end

    UI["Vue 3 + Tailwind v4<br/>8 页面观测站"]

    TH --> ING
    OC -->|/api/v1/sync/*| ING
    ING --> DB
    DB <--> L1
    DB <--> ASR
    DB <--> L2
    DB <--> IMG
    Backend <--> UI
```

---

## 快速安装与本地启动（macOS / Windows / Linux 通用）

### 环境要求
- **操作系统**：**Windows 10/11**、**macOS（Apple Silicon / Intel）**、**Linux** 均可运行
- **Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)（用于后端虚拟环境管理；Windows 可用 `winget install astral-sh.uv` 或 `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`）
- **Node.js 20+** 与 `npm`（用于前端构建/开发）

### 第 1 步：克隆仓库并准备配置文件

**macOS / Linux**：
```bash
git clone https://github.com/zerone1024/viral-radar.git
cd viral-radar
cp .env.example .env
```

**Windows（PowerShell）**：
```powershell
git clone https://github.com/zerone1024/viral-radar.git
cd viral-radar
Copy-Item .env.example .env
```

按需编辑 `.env`（**全部留空也能启动，先体验演示数据**）：

```env
TZ=Asia/Shanghai
DATA_DIR=./data
APP_HOST=127.0.0.1
APP_PORT=8000

# 本机若开启了 Clash/Surge 等 TUN Fake-IP 代理（198.18.0.0/15），设为 true 以便正常下载封面
ALLOW_FAKE_IP_PROXY=false

# 机器端 Bearer Token（用于 OpenCLI 同步与外部 L2 Worker）
WORKER_API_TOKEN=change_me_to_a_random_token

# 采集通道（可选：填入 TikHub API Key 即可自动拉取真实抖音/小红书/YouTube 数据）
COLLECTOR_MODE=auto
TIKHUB_API_KEY=

# L1 快评通道（可选：填入 DeepSeek Key，默认每日 $0.50 硬上限）
L1_MODE=auto
DEEPSEEK_API_KEY=
L1_BASE_URL=https://api.deepseek.com/v1
L1_MODEL=deepseek-flash

# L2 深度拆解通道（设为 true 后网页点击“手动入队 L2”可几秒内由后端直跑 DeepSeek）
L2_INLINE_AUTO_RUN=true
L2_LLM_API_KEY=
L2_LLM_BASE_URL=https://api.deepseek.com/v1
L2_LLM_MODEL=deepseek-flash
```

### 第 2 步：安装并启动后端（三平台统一命令）

`uvicorn --env-file .env` 在 **Windows PowerShell / macOS / Linux** 下行为完全一致，无需手写环境变量导出脚本：

```bash
# 安装后端依赖
uv sync --project backend --python 3.12 --dev

# 自动加载 .env 并启动后端（默认监听 127.0.0.1:8000）
uv run --project backend --python 3.12 uvicorn app.main:app --app-dir backend --env-file .env --host 127.0.0.1 --port 8000
```

### 第 3 步：安装并启动前端

新开一个终端窗口：

```bash
cd frontend
npm install
npm run dev
```

打开浏览器访问 **`http://127.0.0.1:5173`**：
- **还没配外部 Key**：点击仪表盘「**一键加载演示数据**」，即可浏览全部 8 个页面；
- **已配 TikHub + DeepSeek Key**：前往「**创作者**」页点击「添加创作者」（抖音直接填抖音号、`sec_uid` 或手机分享链接），点击右侧 `↻` 立即扫描，即可看到真实作品、真实 WebP 封面、三信号爆款分级、DeepSeek L1/L2 拆解与自动沉淀的 SOP！

### 第 4 步（可选）：跨平台逐字稿（ASR）配置对照

如果希望系统自动提取视频逐字稿，只需按你的操作系统在 `.env` 中任选一种方案（不配也可在作品详情页手动粘贴）：

| 运行平台 | 推荐方案 | 安装依赖 | `.env` 关键配置（搭配 `TIKHUB_API_KEY`） |
|---|---|---|---|
| **macOS（M1~M4）** | 本机免费 `mlx-whisper` | `brew install ffmpeg`<br>`uv tool install mlx-whisper` | `MLX_WHISPER_BIN=mlx_whisper`<br>`FFMPEG_BIN=ffmpeg` |
| **Windows / Linux / Intel Mac** | 本机免费 `openai-whisper` CLI（支持 CUDA / CPU） | Windows：`winget install Gyan.FFmpeg`<br>`uv tool install openai-whisper` | `WHISPER_CLI_BIN=whisper`<br>`WHISPER_CLI_MODEL=turbo`<br>`FFMPEG_BIN=ffmpeg` |
| **全平台 / Docker（零显卡）** | 云端 Whisper 兼容 API（OpenAI / Groq / 硅基流动） | 无需装本地模型（免 `ffmpeg` 亦可直传 MP4） | `WHISPER_API_KEY=sk-...`<br>`WHISPER_BASE_URL=https://api.openai.com/v1`<br>`WHISPER_MODEL=whisper-1` |
| **全平台（传统云端）** | 去水印解析 + 阿里云百炼 Paraformer-v2 | 无需装本地工具 | `QUSHUIYIN_API_URL=...`<br>`QUSHUIYIN_API_KEY=...`<br>`DASHSCOPE_API_KEY=...` |

---

## 进阶用法

### A. 零成本接入 OpenCLI 本机同步（无需 TikHub Key）

如果你已安装 [`@jackwener/opencli`](https://github.com/jackwener/OpenCLI) 并配置了本机 Chrome 扩展（建议在独立 Chrome 配置文件中登录小号、控制扫号频次）：

```bash
# 预览单个抖音创作者标准化结果（--dry-run 不发送请求）
python3 scripts/opencli_sync.py \
  --platform douyin \
  --creator-id MS4wLjABAAAA_your_sec_uid \
  --fetch-profile \
  --dry-run

# 批量同步（支持 --state-file 断点续推与 YouTube 字幕提取）
WORKER_API_TOKEN=change_me_to_a_random_token \
python3 scripts/opencli_sync.py \
  --config creators.json \
  --fetch-video-details \
  --fetch-transcript \
  --state-file .opencli_sync_state.json \
  --server http://127.0.0.1:8000
```

### B. 外部 L2 Worker（适合服务器 + Mac Mini 定时模式）

将 `.env` 中 `L2_INLINE_AUTO_RUN=false`，在本地机器运行或配置每日 `05:15` 定时任务（模板见 `deploy/cron/l2_worker.cron` 与 `deploy/launchd/com.viralradar.l2worker.plist`）：

```bash
WORKER_API_TOKEN=change_me_to_a_random_token \
L2_LLM_API_KEY=sk-... \
L2_LLM_BASE_URL=https://api.deepseek.com/v1 \
L2_LLM_MODEL=deepseek-flash \
python3 scripts/l2_worker.py \
  --api-base http://127.0.0.1:8000 \
  --mode api \
  --limit 5 \
  --auto-create-sop
```

### C. Docker Compose 生产部署（三容器 + 14 天热备）

> **Windows 用户提示**：安装 [Docker Desktop（开启 WSL2 后端）](https://www.docker.com/products/docker-desktop/) 后，在 PowerShell 或 WSL2 中运行下列命令即可一键拉起三容器（无需在 Windows 本机装 Python / Node.js）；容器内推荐搭配 `WHISPER_API_KEY` 或阿里云百炼 Paraformer 提取逐字稿。

先生成 Caddy Basic Auth 密码哈希并在 `.env` 中用**单引号**包裹（防止 `$` 被 Compose 变量插值）：

```bash
docker run --rm caddy:2.9-alpine caddy hash-password --plaintext '你的强密码'
# 写入 .env：BASIC_AUTH_HASH='$2a$14$...'
```

所有部署模式下，**`backend` 容器仅内部 `expose: ["8000"]`，绝不向宿主机暴露公网端口**：

1. **模式 A · 默认本地/内网内部 CA HTTPS（仅发布 `8443:443`）**：
   ```bash
   docker compose -f docker-compose.base.yml -f docker-compose.yml up -d --build
   ```
2. **模式 B · 公网域名自动 Let's Encrypt HTTPS（仅发布 `80` / `443`）**：
   ```bash
   SITE_ADDRESS=radar.yourdomain.com \
   docker compose -f docker-compose.base.yml -f docker-compose.acme.yml up -d --build
   ```
3. **模式 C · 可信上游 TLS 网关 / Dokploy（仅本机环回 `127.0.0.1:8080:80`）**：
   ```bash
   docker compose -f docker-compose.base.yml -f docker-compose.upstream-tls.yml up -d --build
   ```

`backup` 容器每日 `04:30`（`Asia/Shanghai`）通过 `sqlite3 .backup` 在线生成一致性热备并自动清理 14 天前旧快照。在具备 Docker Engine 的主机上可运行 `/bin/sh scripts/verify_docker_ac16.sh` 完成端到端部署验收。

---

## 自动化测试

```bash
# 后端全量测试（评分引擎、证据冻结、L1 预扣账本、L2 租约、SSRF 媒体网关、跨平台 Whisper ASR、密钥脱敏、OpenCLI 同步等）
uv run --project backend --python 3.12 pytest backend/tests -v

# 10,000 作品性能与内存基线测试
uv run --project backend --python 3.12 python scripts/verify_perf_baseline.py --soak-seconds 60

# 前端类型检查、组件单测与生产构建
cd frontend && npm run typecheck && npm run test -- --run && npm run build
```

---

## 致谢与协议

- 架构灵感源自 [@Pluvio9yte（雪踏乌云）](https://x.com/Pluvio9yte/status/2082386081794961733) 的《如何从零开始打造自己的爆款监控系统》；
- 本项目采用 [MIT License](./LICENSE) 开源。
