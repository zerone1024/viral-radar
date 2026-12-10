<div align="center">

# Viral Radar · 跨平台自媒体爆款监控观测站

**把刷对标变成自动化雷达：定时盯紧抖音 / 小红书 / YouTube，用数学公式筛出真爆款，AI 自动拆解并沉淀进你的 SOP 选题库。**

<p>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/FastAPI-Backend-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/Vue_3-Tailwind_CSS_v4-42B883?style=flat-square&logo=vuedotjs&logoColor=white" alt="Vue 3" />
  <img src="https://img.shields.io/badge/SQLite-WAL_10_Tables-003B57?style=flat-square&logo=sqlite&logoColor=white" alt="SQLite WAL" />
  <img src="https://img.shields.io/badge/OS-macOS_%7C_Windows_%7C_Linux-27272A?style=flat-square" alt="Cross Platform" />
  <img src="https://img.shields.io/badge/Docker-3_Containers-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker" />
  <img src="https://img.shields.io/badge/License-MIT-black?style=flat-square" alt="MIT License" />
</p>

<p>
  <a href="#-界面实拍预览">📸 界面预览</a> ·
  <a href="#-核心功能全景">✨ 核心功能</a> ·
  <a href="#-系统架构与数据流">🗺️ 架构图</a> ·
  <a href="#-第三方接口与外部能力清单">🔌 第三方接口</a> ·
  <a href="#-5-分钟快速启动macos--windows--linux">⚡ 快速安装</a> ·
  <a href="#-docker-compose-生产部署">🐳 Docker 部署</a>
</p>

<br />

<img src="./docs/assets/dashboard.png" alt="Viral Radar 仪表盘总览" width="100%" />

</div>

---

## 🎯 为什么你需要 Viral Radar？

做自媒体、内容运营或独立产品增长，手动盯对标账号几乎都会踩中三个坑：

| 传统手动刷对标 | Viral Radar 自动化观测站 |
|---|---|
| 最多凭记忆盯十几个号，漏掉大量黑马同行 | **错峰定时全自动扫描**，抖音 / 小红书 / YouTube 上百个对标号统一托管 |
| 100 万粉大号拿 1 万赞很普通，1 万粉小号拿 1 万赞却是破圈，凭体感极易误判 | **三信号动态基线算法（`R` / `M` / `Tier`）+ 证据冻结**，用数学标准精准区分现象级、爆款与低质爆款 |
| 刷到好内容随手扔进收藏夹，下次写脚本完全用不上 | **L1 控费快评 → 逐字稿提取 → L2 五维深度拆解 → SOP 模式库**，自动提炼可复用的钩子公式、叙事结构与执行检查单 |
| 重型监控系统动辄需要 PostgreSQL + Redis + Celery，个人根本维护不起 | **单机极简架构（FastAPI + SQLite WAL 10 表 + Vue 3）**，一台笔记本或 1C2G 小主机即可 7×24 运行 |

> **零门槛先体验**：无需任何 API Key 即可启动，点击仪表盘「**一键加载演示数据**」即可完整体验全部 8 个页面；后续按需填入 Key，逐项解锁真实采集、AI 拆解与语音转写。

---

## 📸 界面实拍预览

### 1. 爆款流 · 多平台量化筛爆
克制型视觉设计（仅爆款分级着饱和色：`T3 现象级红` / `T2 爆款橙` / `T1 小爆琥珀`），一眼锁定高 `R` 倍数与高 `M` 破圈比作品；支持按平台、等级、长青/时效生命周期与关键词组合筛选。

<img src="./docs/assets/boom-feed.png" alt="Viral Radar 爆款流" width="100%" />

### 2. 作品详情 · 证据冻结 + DeepSeek 五维深度拆解 + 逐字稿
每条爆款完整留存**首次评级冻结快照**（基线、粉丝数、体量层与 20 条中位数样本），搭配 **DeepSeek L1 快评**、**L2 五维深度拆解**（开场钩子 / 叙事结构 / 情绪触发点 / 可直接复用要素 / 不可复制背景）与**视频逐字稿提取**，支持一键沉淀至 SOP 库或导出 Markdown。

<img src="./docs/assets/work-detail.png" alt="Viral Radar 作品详情与五维深度拆解" width="100%" />

### 3. SOP 选题模式库 · 把爆款变成长期弹药
从真实爆款中自动提炼**钩子公式**、**结构模板**与**拍摄前执行检查单**，默认长青模式优先置顶，每条 SOP 保留原爆款无损回跳链接与资产保护。

<img src="./docs/assets/sop-library.png" alt="Viral Radar SOP 模式库" width="100%" />

---

## ✨ 核心功能全景

### 1. 跨平台对标监控与自动化采集
- 统一管理 **抖音 / 小红书 / YouTube** 对标创作者与历史粉丝快照；
- **抖音智能账号解析**：手机上复制的**抖音号（`unique_id`）**、**分享短链（`v.douyin.com/...`）**、**主页 URL** 或 **`sec_uid`** 均可直接添加，后端自动换取 `sec_uid` 并补全真实昵称与粉丝数；
- 内置 **APScheduler 错峰定时扫描**（默认 `20:00` 抖音 / `20:10` 小红书 / `20:20` YouTube，`Asia/Shanghai`），也支持创作者页单点立即扫描、网页 JSON 批量导入及标准 Machine Sync API（`/api/v1/sync/*`）。

### 2. 三信号爆款评分引擎 & 证据冻结
- **信号一 `R` 值（账号内相对倍数）**：`当前核心指标 / 同口径最近 20 条中位数`（下界 `1.0` 防除零；抖音看点赞，小红书看点赞+收藏，YouTube 默认看播放量且可在设置中切换点赞）；
- **信号二 `M` 值（跨圈层破圈度）**：`点赞数 / 粉丝数`（自动过滤基线极低的伪爆款，零粉账号强制防除零与防伪破圈）；
- **信号三 `Tier`（粉丝体量分档）**：`C`（`<1w`, 基准 `0.30`）/ `B`（`<10w`, `0.15`）/ `A`（`<100w`, `0.08`）/ `S`（`>=100w`, `0.04`）；
- **五档科学分级**：`T3 现象级`（`R≥8 & M≥3×基准`）、`T2 爆款`（`R≥4 & M≥1.5×基准`）、`T1 小爆`（`R≥2 & M≥1×基准`）、`low_quality 低质爆款`、`ordinary 普通`；
- **证据冻结防回溯偏差**：首次有效评级永久冻结当时的中位数基线、粉丝快照与 20 条样本，绝不因账号后续涨粉或大盘波动改写历史判定。

### 3. 两级控费 AI 归因引擎 + SOP 自动沉淀
- **L1 快评（控费防爆账）**：
  - 严格 6 字段 JSON Schema 输出（摘要、1–4 条核心爆因、置信度、注意事项、`时效 / 长青` 生命周期判定与理由）；
  - **两阶段持久化预扣账本（默认 `$0.50/天` 硬上限）**：发请求前先写入 SQLite 预扣最坏费用上界（`10⁻¹² USD` 向上取整），进程崩溃重启绝不超支，从旧备份恢复当日自动冻结至次日零点。
- **L2 五维深度拆解 + 自动联动逐字稿 + SOP 沉淀**：
  - 点击「手动入队 L2 / 重入 L2 队列」时，若视频尚无逐字稿且已配置 ASR，系统**自动先提取并保存逐字稿填充至页面**，再结合逐字稿全文执行五维深度拆解（**开场钩子、叙事结构、情绪与传播触发点、可直接复用要素、不可复制背景**），一键写入 **SOP 选题模式库**；
  - 支持两种执行方式：**内置网页直跑模式**（`L2_INLINE_AUTO_RUN=true`，点击后直出结果）或 **外部 Worker API 模式**（Bearer Token + UUID 租约防重 + 零依赖脚本 `scripts/l2_worker.py`）。

### 4. 跨平台高精度逐字稿提取（云端阿里云百炼 Qwen3-ASR-Flash + 可选 DeepSeek 轻量纠错）
- **商业级首选（推荐，Win / Mac / Linux / Docker 零本地模型）**：直接复用 `TIKHUB_API_KEY` 获取抖音/小红书无水印直链，**只需再填 1 个阿里云百炼 `DASHSCOPE_API_KEY`** 即可调用最新 **`qwen3-asr-flash-filetrans`**（或 `paraformer-v2`）云端大模型语音识别——中英专有名词、抗 BGM 与标点分段均达商业级水准，无需另买去水印接口或 OSS 存储桶；
- **可选 DeepSeek 轻量保真纠错（`TRANSCRIPT_LLM_PROOFREAD=true`）**：在 ASR 出稿后结合视频标题与上下文，分段修正残留的同音专有名词与误断句（内置长度防缩写守卫，绝不删减或改写口播原意）；
- **本机免费离线备选**：支持 `sherpa-onnx`（SenseVoice INT8 + Silero VAD + 中文标点）、Whisper 兼容 API（硅基流动 / OpenAI / Groq）及 YouTube `yt-dlp` + Whisper；
- 纯图文作品直达 `not_applicable` 不阻塞 L2；前端支持**人工粘贴/精校逐字稿**（最高优先级，绝不被后台 ASR 覆盖）。

### 5. 防破图封面代理 & 生产级安全
- **SafeMediaFetcher**：服务端代理下载抖音 `HEIC` / JPEG / PNG 并转码为本地 WebP 缓存，彻底解决防盗链与浏览器不支持 HEIC 破图问题；内置逐跳公网 IP 绑定防 SSRF 与 `10MB` 流式截断（支持 `ALLOW_FAKE_IP_PROXY=true` 兼容 Clash/Surge TUN 代理）；
- **四通道鉴权 & 全路径脱敏**：管理端由 Caddy HTTPS + Basic Auth 保护，机器接口由常量时间比对 Bearer Token 保护，全站 API 响应、日志、报错信息与前端构建产物零明文密钥泄露；
- **自动化热备**：每日 `04:30` 通过 `sqlite3 .backup` 在线生成一致性热备并自动清理 14 天前旧快照。

---

## 🗺️ 系统架构与数据流

<div align="center">
  <img src="./docs/assets/architecture.svg" alt="Viral Radar 系统架构与全链路数据流" width="100%" />
</div>

---

## 🔌 第三方接口与外部能力清单

Viral Radar 采用**全插件化适配器设计**，所有外部接口均为**按需可选**——不配置任何 Key 也能以演示模式完整启动，需要哪项能力就填哪项配置：

| 模块 | 第三方接口 / 工具 | 作用说明 | 是否必选 | 费用与替代方案 | 对应环境变量 |
|---|---|---|---|---|---|
| **多平台数据采集** | **[TikHub API](https://api.tikhub.io)** | 托管采集抖音（含抖音号/短链解析 `sec_uid`）、小红书、YouTube 创作者资料、作品指标及无水印视频直链，无需登录个人账号、零封号风险 | 采集真实数据推荐 | 按量计费（单次采集极低）；也可不配，通过网页 JSON 导入或 `/api/v1/sync/*` 推入自有数据 | `TIKHUB_API_KEY`<br>`TIKHUB_BASE_URL` |
| **L1 快评 & L2 深度拆解** | **[DeepSeek API](https://platform.deepseek.com)**（或任意 OpenAI 兼容模型） | 执行 L1 六字段控费快评（默认 `deepseek-flash`）与 L2 五维深度拆解 + SOP 提炼；兼容 OpenAI / 硅基流动 / OpenRouter / 本地 Ollama 等 `/v1/chat/completions` 接口 | 开启 AI 归因必选 | 极低成本，内置默认 `$0.50/天` 硬上限预扣账本防止失控 | `DEEPSEEK_API_KEY`（或 `LLM_API_KEY`）<br>`L1_BASE_URL` / `L1_MODEL`<br>`L2_LLM_API_KEY` / `L2_LLM_MODEL` |
| **逐字稿（方案 A · 云端商业级首选）** | **[阿里云百炼 DashScope](https://bailian.console.aliyun.com)**（`qwen3-asr-flash-filetrans` / `paraformer-v2`） | 复用 TikHub 无水印直链，自动传临时 OSS 异步识别；中英专有名词、复杂口播与标点准确率最高，免本地显卡/模型 | **强烈推荐（四选一）** | 按时长计费（约 1~3 分钱/条，含新人免费额度）；仅需 1 个 Key | `DASHSCOPE_API_KEY`<br>`DASHSCOPE_ASR_MODEL` |
| **逐字稿（方案 B · 本机免费离线）** | **[sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)**（SenseVoice INT8 + Silero VAD + 标点）+ **FFmpeg** | 全平台 CPU 本地离线转写，零复读，一键 `python3 scripts/download_sensevoice.py` 下载 | 可选（四选一） | **100% 免费** | `SENSEVOICE_MODEL_DIR`<br>`SILERO_VAD_MODEL`<br>`FFMPEG_BIN` |
| **逐字稿（方案 C · 云端 Whisper API）** | **硅基流动 `FunAudioLLM/SenseVoiceSmall`** / OpenAI / Groq API | 兼容 `/v1/audio/transcriptions` 的云端语音转写，免装 `ffmpeg` 亦可直传 MP4 | 可选（四选一） | 按时长计费（含新人免费额度） | `WHISPER_API_KEY`<br>`WHISPER_BASE_URL`<br>`WHISPER_MODEL` |
| **逐字稿（方案 D · 本机 Whisper）** | **`mlx-whisper`（Mac）** / **`openai-whisper`（Win/Linux）** + **FFmpeg** | 备选本机 Whisper CLI（已内置防幻觉复读参数与中文标点引导） | 可选（四选一） | **完全免费** | `MLX_WHISPER_BIN` / `WHISPER_CLI_BIN`<br>`FFMPEG_BIN` |
| **YouTube 音轨提取** | **[yt-dlp](https://github.com/yt-dlp/yt-dlp)** | 搭配 Whisper 提取 YouTube 视频音轨生成逐字稿 | 可选 | **开源免费** | `YTDLP_BIN` |

---

## ⚡ 5 分钟快速启动（macOS / Windows / Linux）

### 环境要求
- **操作系统**：**Windows 10/11**、**macOS（Apple Silicon / Intel）**、**Linux** 均可运行
- **Python 3.12+** 与 [`uv`](https://docs.astral.sh/uv/)（Windows 安装：`winget install astral-sh.uv` 或 `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`）
- **Node.js 20+** 与 `npm`

### 第 1 步：克隆仓库并准备 `.env`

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

# 机器端 Bearer Token（用于外部 L2 Worker 与 Machine Sync API）
WORKER_API_TOKEN=change_me_to_a_random_token

# 采集通道（可选：填入 TikHub API Key 自动拉取真实抖音/小红书/YouTube 数据）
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

`uvicorn --env-file .env` 在 **Windows PowerShell / macOS / Linux** 下行为完全一致：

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

浏览器打开 **`http://127.0.0.1:5173`**：
- **零 Key 快速体验**：点击仪表盘「**一键加载演示数据**」，立即浏览全部 8 个页面；
- **接入真实数据**：填入 `TIKHUB_API_KEY` 与 `DEEPSEEK_API_KEY` 后重启后端，前往「**创作者**」页添加抖音号 / 小红书 ID / YouTube 频道并点击右侧 `↻` 立即扫描，即可看到真实作品、WebP 封面、三信号爆款分级、DeepSeek 拆解与 SOP 沉淀。

### 第 4 步（可选）：开启自动逐字稿（商业级首选阿里云百炼）

| 运行平台 | 推荐方案 | 安装依赖 | `.env` 关键配置（搭配 `TIKHUB_API_KEY`） |
|---|---|---|---|
| **全平台商业级首选（Win / Mac / Linux / Docker）** | **阿里云百炼 `qwen3-asr-flash-filetrans`**（或 `paraformer-v2`） | 无需本地模型/显卡（有 `ffmpeg` 更省上传流量，无亦可直传） | `DASHSCOPE_API_KEY=sk-...`<br>`DASHSCOPE_ASR_MODEL=qwen3-asr-flash-filetrans` |
| **全平台本机免费离线** | 本机 `SenseVoice INT8 + Silero VAD + 中文标点` | 安装 `ffmpeg` + 运行 `python3 scripts/download_sensevoice.py` | `SENSEVOICE_MODEL_DIR=<脚本输出路径>`<br>`SILERO_VAD_MODEL=<脚本输出路径>`<br>`FFMPEG_BIN=ffmpeg` |
| **云端 Whisper 兼容 API** | 硅基流动 `FunAudioLLM/SenseVoiceSmall` / OpenAI / Groq | 无需装本地模型 | `WHISPER_API_KEY=sk-...`<br>`WHISPER_BASE_URL=https://api.siliconflow.cn/v1`<br>`WHISPER_MODEL=FunAudioLLM/SenseVoiceSmall` |
| **本机 Whisper 备选** | Mac `mlx-whisper` 或 Win/Linux `openai-whisper` CLI | `uv tool install mlx-whisper` 或 `openai-whisper` | `MLX_WHISPER_BIN=mlx_whisper` 或 `WHISPER_CLI_BIN=whisper`<br>`FFMPEG_BIN=ffmpeg` |

---

## 🐳 Docker Compose 生产部署

> **Windows 用户提示**：安装 [Docker Desktop（开启 WSL2 后端）](https://www.docker.com/products/docker-desktop/) 后，在 PowerShell 或 WSL2 中运行下列命令即可一键拉起三容器（无需在 Windows 本机装 Python / Node.js）；容器内推荐搭配 `WHISPER_API_KEY` 或百炼 Paraformer 提取逐字稿。

先生成 Caddy Basic Auth 密码哈希并在 `.env` 中用**单引号**包裹（防止 `$` 被 Compose 变量插值）：

```bash
docker run --rm caddy:2.9-alpine caddy hash-password --plaintext '你的强密码'
# 写入 .env：BASIC_AUTH_HASH='$2a$14$...'
```

所有部署模式下，**`backend` 容器仅内部 `expose: ["8000"]`，绝不向宿主机暴露公网端口**：

1. **模式 A · 本地/内网内部 CA HTTPS（仅发布 `8443:443`）**：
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

### 可选：外部 L2 Worker 定时模式

如果你希望把轻量服务部署在云主机，而在本地电脑每天定时批量执行 L2 拆解，可将 `.env` 中 `L2_INLINE_AUTO_RUN=false`，配合零依赖脚本 `scripts/l2_worker.py`（定时模板见 `deploy/cron/l2_worker.cron` 与 `deploy/launchd/com.viralradar.l2worker.plist`）：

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

---

## 🧪 自动化测试

```bash
# 后端全量测试（评分引擎、证据冻结、L1 预扣账本、L2 租约、SSRF 媒体网关、跨平台 Whisper ASR、密钥脱敏等）
uv run --project backend --python 3.12 pytest backend/tests -v

# 10,000 作品性能与内存基线测试
uv run --project backend --python 3.12 python scripts/verify_perf_baseline.py --soak-seconds 60

# 前端类型检查、组件单测与生产构建
cd frontend && npm run typecheck && npm run test -- --run && npm run build
```

---

## 📄 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
