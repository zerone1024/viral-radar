<script setup lang="ts">
import { ExternalLink, ShieldCheck, Terminal } from 'lucide-vue-next'
</script>

<template>
  <div class="space-y-6">
    <div class="flex items-center justify-between flex-wrap gap-3">
      <div>
        <h1 class="text-xl font-semibold text-zinc-900">机器接口与自动化同步文档 (API Docs)</h1>
        <p class="text-xs text-zinc-500 mt-0.5">
          外部 L2 深度拆解 Worker 与 Machine Sync 批量同步接口接入规范（Bearer Token 独立鉴权通道）
        </p>
      </div>

      <div class="flex items-center gap-2.5">
        <a
          href="/api/v1/openapi.json"
          target="_blank"
          rel="noopener noreferrer"
          class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-zinc-200 bg-white text-xs text-zinc-700 hover:bg-zinc-50"
        >
          OpenAPI JSON (/api/v1/openapi.json) <ExternalLink class="w-3 h-3" />
        </a>
        <a
          href="/docs"
          target="_blank"
          rel="noopener noreferrer"
          class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs font-medium hover:bg-zinc-800"
        >
          Swagger UI (/docs) <ExternalLink class="w-3 h-3" />
        </a>
      </div>
    </div>

    <!-- Auth Matrix -->
    <section class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-3">
      <div class="flex items-center gap-2 text-sm font-semibold text-zinc-900">
        <ShieldCheck class="w-4 h-4" />
        <h2>1. 四通道鉴权与机器 Bearer 规范</h2>
      </div>
      <p class="text-xs text-zinc-600 leading-relaxed">
        生产环境通过 Caddy HTTP Basic Auth 保护全部浏览器管理页面与浏览器导入接口；而
        <code class="px-1.5 py-0.5 rounded bg-zinc-100">/api/v1/worker/*</code> 与
        <code class="px-1.5 py-0.5 rounded bg-zinc-100">/api/v1/sync/*</code> 豁免 Basic Auth，由后端使用常量时间比对强制校验
        <code class="px-1.5 py-0.5 rounded bg-zinc-100">Authorization: Bearer &lt;WORKER_API_TOKEN&gt;</code>：
      </p>
      <ul class="list-disc list-inside text-xs text-zinc-600 space-y-1">
        <li>服务端未配置 <code>WORKER_API_TOKEN</code>：固定返回 <strong>503 Service Unavailable</strong></li>
        <li>缺失或错误 Bearer Token：固定返回 <strong>401 Unauthorized</strong></li>
        <li>租约已过期（实时校验 <code>now &gt; lease_expires_at</code>）或令牌被重领替换：返回 <strong>409 Conflict</strong> 且零写入</li>
        <li>已完成任务凭原 <code>completed_lease_token</code> 重复提交（即使已过原租约期限）：幂等返回 <strong>200 OK</strong> 且不重复创建 SOP</li>
      </ul>
    </section>

    <!-- L2 Worker API -->
    <section class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-4">
      <h2 class="text-sm font-semibold text-zinc-900">2. L2 深度拆解 Worker API 契约</h2>
      <div class="grid grid-cols-1 md:grid-cols-3 gap-3 text-xs">
        <div class="p-3.5 rounded-xl bg-zinc-50 border border-zinc-200/70 space-y-1">
          <div class="font-mono font-semibold text-zinc-900">POST /api/v1/worker/l2/claim</div>
          <p class="text-zinc-500">原子认领前置证据已收敛任务，颁发唯一 UUID <code>lease_token</code> 与 30 分钟租约。</p>
        </div>
        <div class="p-3.5 rounded-xl bg-zinc-50 border border-zinc-200/70 space-y-1">
          <div class="font-mono font-semibold text-zinc-900">POST /api/v1/worker/l2/{id}/submit</div>
          <p class="text-zinc-500">提交 5 大必填拆解字段（hook / structure / triggers / replicable_elements / non_replicable_context）及可选自动沉淀 SOP。</p>
        </div>
        <div class="p-3.5 rounded-xl bg-zinc-50 border border-zinc-200/70 space-y-1">
          <div class="font-mono font-semibold text-zinc-900">POST /api/v1/worker/l2/{id}/fail</div>
          <p class="text-zinc-500">租约有效期内上报拆解失败，自动累加尝试次数（&lt;3 回退 pending，≥3 置 failed）。</p>
        </div>
      </div>

      <pre class="p-4 rounded-xl bg-zinc-900 text-zinc-100 text-xs font-mono overflow-x-auto leading-relaxed"># 1. 认领任务 (curl 示例)
curl -X POST https://localhost:8443/api/v1/worker/l2/claim \
  -H "Authorization: Bearer $WORKER_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"worker_id": "macbook-l2", "limit": 2}'

# 2. 使用内置零依赖 Python 参考 Worker (支持 --env-file / --ca-cert，每日 05:15 定时执行)
# Mode A (默认内部 CA HTTPS 8443) / Mode B (公网 HTTPS) / Mode C (127.0.0.1:8080) / 本地开发 (127.0.0.1:8000)
python3 scripts/l2_worker.py --env-file ./.env --api-base https://localhost:8443 --ca-cert ./caddy_root.crt --mode api --limit 5 --auto-create-sop</pre>
    </section>

    <!-- Machine Sync API -->
    <section class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-4">
      <div class="flex items-center gap-2 text-sm font-semibold text-zinc-900">
        <Terminal class="w-4 h-4" />
        <h2>3. Machine Sync API 自动化批量同步接口</h2>
      </div>
      <p class="text-xs text-zinc-600 leading-relaxed">
        除内置 TikHub API 自动采集外，系统提供标准化的 Machine Sync API，供外部脚本、定时任务或自动化工作流按批次幂等推送创作者资料、作品数据与逐字稿：
      </p>
      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 text-xs font-mono">
        <div class="p-3 rounded-xl bg-zinc-50 border border-zinc-200/70">POST /api/v1/sync/creators</div>
        <div class="p-3 rounded-xl bg-zinc-50 border border-zinc-200/70">POST /api/v1/sync/works</div>
        <div class="p-3 rounded-xl bg-zinc-50 border border-zinc-200/70">POST /api/v1/sync/transcripts</div>
        <div class="p-3 rounded-xl bg-zinc-50 border border-zinc-200/70">POST /api/v1/sync/import</div>
      </div>

      <pre class="p-4 rounded-xl bg-zinc-900 text-zinc-100 text-xs font-mono overflow-x-auto leading-relaxed"># 批量推送创作者与作品（按 batch_id + observed_at 幂等防倒退）
curl -X POST http://127.0.0.1:8000/api/v1/sync/works \
  -H "Authorization: Bearer $WORKER_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"batch_id": "sync-20261210-01", "creators": [{"platform": "douyin", "platform_id": "MS4wLjABAAAA_xxx", "name": "对标博主", "followers": 50000, "posts": []}]}'</pre>
    </section>
  </div>
</template>
