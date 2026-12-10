<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { ArrowLeft, Copy, ExternalLink, Sparkles } from 'lucide-vue-next'
import { apiClient } from '../api/client'
import type { WorkDetailResponse } from '../api/types'
import CoverImage from '../components/CoverImage.vue'
import GradeBadge from '../components/GradeBadge.vue'
import PlatformBadge from '../components/PlatformBadge.vue'
import { formatCompactCount, formatDateTime, isSafePlatformWorkUrl, tierLabel } from '../utils/format'

const route = useRoute()
const detail = ref<WorkDetailResponse | null>(null)
const loadedWorkId = ref<number | null>(null)
const loading = ref(true)
const activeTab = ref<'L1' | 'L2'>('L1')
const showFrozenSamples = ref(false)
const manualTranscriptText = ref('')
const transcriptDirty = ref(false)
const statusToast = ref('')
const savingTranscript = ref(false)
const savingSop = ref(false)
let latestLoadSeq = 0

const workId = computed(() => Number(route.params.id))

const safeExternalWorkUrl = computed(() => {
  const w = detail.value?.work
  if (!w || !w.work_url) return null
  if (w.work_url_safe === false) return null
  return isSafePlatformWorkUrl(w.platform, w.work_url) ? w.work_url.trim() : null
})

async function loadDetail(preserveEditorOnSameWork = false) {
  const targetId = workId.value
  if (!targetId || Number.isNaN(targetId)) return
  const seq = ++latestLoadSeq
  const switchingWork = loadedWorkId.value !== targetId

  // [P1-04]: Clear stale entity & editor state immediately when navigating to another work ID
  if (switchingWork) {
    detail.value = null
    loadedWorkId.value = null
    manualTranscriptText.value = ''
    transcriptDirty.value = false
    showFrozenSamples.value = false
  }
  loading.value = switchingWork || !detail.value

  try {
    const res = await apiClient.getWorkDetail(targetId)
    // [P1-04]: Only adopt response if request generation AND active route work ID AND returned entity ID all match!
    if (seq !== latestLoadSeq || workId.value !== targetId || res.work.id !== targetId) {
      return
    }
    detail.value = res
    loadedWorkId.value = res.work.id
    const serverTranscript = res.transcript?.content || ''
    if (!preserveEditorOnSameWork || switchingWork) {
      manualTranscriptText.value = serverTranscript
      transcriptDirty.value = false
    } else if (!transcriptDirty.value && serverTranscript && serverTranscript !== manualTranscriptText.value) {
      manualTranscriptText.value = serverTranscript
    }
  } finally {
    if (seq === latestLoadSeq && workId.value === targetId) {
      loading.value = false
    }
  }
}

watch(
  () => route.params.id,
  () => {
    loadDetail(false)
  }
)
onMounted(() => {
  loadDetail(false)
})

function notify(msg: string) {
  statusToast.value = msg
  setTimeout(() => {
    if (statusToast.value === msg) statusToast.value = ''
  }, 3500)
}

async function handleRegrade() {
  const targetId = loadedWorkId.value
  if (!targetId || targetId !== workId.value) return
  try {
    const res = await apiClient.regradeWork(targetId)
    if (workId.value === targetId && res.work.id === targetId) {
      detail.value = res
      loadedWorkId.value = res.work.id
      notify('已基于冻结分母重新判定当前等级')
    }
  } catch (err: any) {
    if (workId.value === targetId) notify(`重判失败: ${err?.message}`)
  }
}

async function pollAnalysisResult(targetId: number, level: 'L1' | 'L2', expectAutoTranscript = false) {
  let announcedTranscript = !expectAutoTranscript
  for (let i = 0; i < 90; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1500))
    if (workId.value !== targetId) return
    await loadDetail(true)
    const d = detail.value
    if (!d || d.work.id !== targetId) return
    if (level === 'L2' && !announcedTranscript && d.transcript?.status === 'completed' && d.transcript.content) {
      announcedTranscript = true
      if (!transcriptDirty.value) {
        manualTranscriptText.value = d.transcript.content
      }
      notify('逐字稿已自动提取并填充保存，正在结合逐字稿执行 DeepSeek L2 深度拆解...')
    }
    const q = level === 'L1' ? d.l1_state?.queue : d.l2_state?.queue
    if (level === 'L1' && d.l1_analysis && (!q || q.status === 'completed')) {
      notify('DeepSeek L1 快评已完成')
      return
    }
    if (level === 'L2' && d.l2_analysis && (!q || q.status === 'completed')) {
      notify('DeepSeek L2 深度拆解已完成并同步至页面')
      return
    }
    if (q && (q.status === 'failed' || q.status === 'cancelled')) {
      notify(`${level} 分析未完成（${q.status}${q.error_message ? `: ${q.error_message}` : ''}）`)
      return
    }
  }
}

async function handleRunL1() {
  const targetId = loadedWorkId.value
  if (!targetId || targetId !== workId.value) return
  try {
    await apiClient.triggerWorkL1(targetId)
    if (workId.value === targetId) {
      notify('L1 快评已提交 DeepSeek，正在生成...')
      await loadDetail(true)
      pollAnalysisResult(targetId, 'L1')
    }
  } catch (err: any) {
    if (workId.value === targetId) {
      notify(`L1 触发受阻 (${err?.status || ''}): ${err?.message}`)
      await loadDetail(true)
    }
  }
}

async function handleEnqueueL2() {
  const targetId = loadedWorkId.value
  if (!targetId || targetId !== workId.value) return
  try {
    const res = await apiClient.triggerWorkL2(targetId)
    if (workId.value === targetId) {
      const autoTr = Boolean(res?.transcript_auto_triggered)
      notify(
        autoTr
          ? '正在自动提取逐字稿并填充保存，完成后立即结合逐字稿执行 DeepSeek L2 深度拆解...'
          : 'L2 深度拆解已入队，正在结合逐字稿执行并回写...'
      )
      await loadDetail(true)
      pollAnalysisResult(targetId, 'L2', autoTr)
    }
  } catch (err: any) {
    if (workId.value === targetId) notify(`L2 入队失败: ${err?.message}`)
  }
}

async function handleSaveTranscript() {
  const targetId = workId.value
  // [P1-04]: Refuse to save unless the currently loaded detail entity matches the active route work ID!
  if (!detail.value || loadedWorkId.value !== targetId || detail.value.work.id !== targetId) {
    notify('当前作品详情尚未加载完成，已阻止跨作品保存')
    return
  }
  const textToSave = manualTranscriptText.value
  if (!textToSave.trim()) {
    notify('逐字稿正文不能为空')
    return
  }
  savingTranscript.value = true
  try {
    await apiClient.saveManualTranscript(targetId, textToSave)
    if (workId.value === targetId) {
      notify('人工逐字稿已保存（最高优先级保护生效）')
      await loadDetail(false)
    }
  } catch (err: any) {
    if (workId.value === targetId) notify(`保存失败: ${err?.message}`)
  } finally {
    savingTranscript.value = false
  }
}

async function pollTranscriptResult(targetId: number) {
  for (let i = 0; i < 60; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 2000))
    if (workId.value !== targetId) return
    await loadDetail(false)
    const st = detail.value?.transcript?.status
    if (st === 'completed') {
      notify('逐字稿自动提取完成！')
      return
    }
    if (st === 'failed' || st === 'skipped_unconfigured') {
      const err = detail.value?.transcript?.error_message || st
      notify(`逐字稿提取未完成（${err}）`)
      return
    }
    if (st === 'not_applicable') {
      notify('纯图文作品无需语音转文字')
      return
    }
  }
}

async function handleExtractTranscript() {
  const targetId = loadedWorkId.value
  if (!targetId || targetId !== workId.value) return
  try {
    await apiClient.triggerTranscriptExtract(targetId, false)
    if (workId.value === targetId) {
      transcriptDirty.value = false
      notify('已触发逐字稿提取，本机 SenseVoice + VAD 正在高精度识别（约 5~15 秒）...')
      await loadDetail(true)
      pollTranscriptResult(targetId)
    }
  } catch (err: any) {
    if (workId.value === targetId) notify(`触发提取失败: ${err?.message}`)
  }
}

async function handleSaveToSop() {
  if (!detail.value?.l2_analysis) return
  savingSop.value = true
  const w = detail.value.work
  const r = detail.value.l2_analysis.result
  try {
    await apiClient.createSop({
      title: `【拆解沉淀】${(w.title || '爆款作品').slice(0, 32)}`,
      category: '爆款拆解',
      platforms: [w.platform],
      life: detail.value.l2_analysis.life || '长青',
      hook_formula: r.hook,
      structure_template: r.structure,
      triggers: Array.isArray(r.triggers) ? r.triggers : [String(r.triggers)],
      checklist: Array.isArray(r.replicable_elements) ? r.replicable_elements : [String(r.replicable_elements)],
      anti_patterns: r.non_replicable_context,
      notes: r.verdict_summary || '',
      primary_work_id: w.id,
      source_analysis_id: detail.value.l2_analysis.id,
    })
    notify('已沉淀至 SOP 模式库')
    await loadDetail()
  } catch (err: any) {
    notify(err?.status === 409 ? '该 L2 分析已存在关联 SOP' : `沉淀失败: ${err?.message}`)
  } finally {
    savingSop.value = false
  }
}

async function handleCopyMarkdown() {
  if (!detail.value) return
  const w = detail.value.work
  const l1 = detail.value.l1_analysis?.result
  const l2 = detail.value.l2_analysis?.result
  const md = [
    `# ${w.title}`,
    `- 平台：${w.platform} | 作者：${w.author_name_snapshot} | 等级：${w.grade} (R=${w.r_value}, M=${w.m_value})`,
    `- 冻结基线：${detail.value.frozen_snapshot.frozen_baseline ?? '未冻结'} (${detail.value.metric_unit_label})`,
    l1 ? `\n## L1 快评 (${l1.life})\n${l1.summary}\n- 因素：${l1.factors.join('；')}` : '',
    l2 ? `\n## L2 深度分析\n- **钩子**：${l2.hook}\n- **结构**：${l2.structure}\n- **不可复制背景**：${l2.non_replicable_context}` : '',
  ]
    .filter(Boolean)
    .join('\n')
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(md)
  }
  notify('已复制完整拆解 Markdown')
}

const maxSnapMetric = computed(() => {
  if (!detail.value?.snapshots.length) return 1
  return Math.max(...detail.value.snapshots.map((s) => s.likes || 1), 1)
})
</script>

<template>
  <div class="space-y-6">
    <div class="flex items-center justify-between gap-3 flex-wrap">
      <RouterLink to="/boom" class="inline-flex items-center gap-1.5 text-xs text-zinc-500 hover:text-zinc-900">
        <ArrowLeft class="w-3.5 h-3.5" /> 返回爆款流
      </RouterLink>

      <div v-if="detail" class="flex items-center gap-2">
        <button
          type="button"
          class="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg border border-zinc-200 bg-white text-xs text-zinc-700 hover:bg-zinc-50"
          @click="handleCopyMarkdown"
        >
          <Copy class="w-3.5 h-3.5" /> 导出 Markdown
        </button>
        <button
          type="button"
          class="px-3 py-1.5 rounded-lg border border-zinc-200 bg-white text-xs text-zinc-700 hover:bg-zinc-50"
          @click="handleRegrade"
        >
          重判等级
        </button>
      </div>
    </div>

    <div v-if="statusToast" class="px-4 py-2.5 rounded-xl bg-zinc-900 text-white text-xs">
      {{ statusToast }}
    </div>

    <div v-if="loading" class="bg-white rounded-2xl border border-zinc-200/80 p-12 text-center text-xs text-zinc-400">
      正在加载作品深度报告...
    </div>

    <template v-else-if="detail">
      <!-- Work Header -->
      <div class="bg-white rounded-2xl border border-zinc-200/80 p-6 flex items-start gap-5">
        <CoverImage :work-id="detail.work.id" :alt="detail.work.title" size-class="w-20 h-28" />
        <div class="min-w-0 flex-1 space-y-2">
          <div class="flex items-center gap-2 flex-wrap">
            <GradeBadge :grade="detail.work.grade" />
            <PlatformBadge :platform="detail.work.platform" />
            <span class="text-xs text-zinc-500">{{ detail.work.content_type }}</span>
            <span v-if="detail.work.is_demo" class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-500 text-xs">
              [演示]
            </span>
            <span
              v-if="detail.work.is_protected_asset"
              class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-600 text-xs"
            >
              已保护研究资产
            </span>
          </div>

          <h1 class="text-lg font-semibold text-zinc-900 leading-snug">
            {{ detail.work.title || '无标题作品' }}
          </h1>

          <div class="flex items-center gap-4 text-xs text-zinc-500 flex-wrap">
            <span>
              创作者：
              <RouterLink
                v-if="detail.work.creator_id"
                :to="`/creators/${detail.work.creator_id}`"
                class="text-zinc-800 font-medium underline underline-offset-2"
              >
                {{ detail.work.author_name_snapshot }}
              </RouterLink>
              <span v-else class="text-zinc-700 font-medium">
                {{ detail.work.author_name_snapshot }}（原账号已移除，资产保留）
              </span>
            </span>
            <span>发布时间：{{ formatDateTime(detail.work.create_time) }}</span>
            <a
              v-if="safeExternalWorkUrl"
              :href="safeExternalWorkUrl"
              target="_blank"
              rel="noopener noreferrer"
              data-testid="safe-work-url-link"
              class="inline-flex items-center gap-1 text-zinc-700 hover:text-zinc-950"
            >
              原作品链接 <ExternalLink class="w-3 h-3" />
            </a>
            <span
              v-else-if="detail.work.work_url"
              data-testid="blocked-work-url-text"
              class="text-zinc-400"
            >
              非白名单作品地址（已禁用外跳）
            </span>
          </div>
        </div>
      </div>

      <!-- 6 Core Metrics + Embedded Evidence Freeze Snapshot Bar (Matches 02-ui-detail.jpg) -->
      <div class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-5">
        <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-4">
          <div>
            <div class="text-xs text-zinc-400">点赞</div>
            <div class="mt-1 text-xl font-semibold text-zinc-900">{{ formatCompactCount(detail.work.likes) }}</div>
          </div>
          <div>
            <div class="text-xs text-zinc-400">评论</div>
            <div class="mt-1 text-xl font-semibold text-zinc-900">{{ formatCompactCount(detail.work.comments) }}</div>
          </div>
          <div v-if="detail.work.platform === 'youtube'">
            <div class="text-xs text-zinc-400">播放量</div>
            <div class="mt-1 text-xl font-semibold text-zinc-900">{{ formatCompactCount(detail.work.views) }}</div>
          </div>
          <div v-else>
            <div class="text-xs text-zinc-400">收藏</div>
            <div class="mt-1 text-xl font-semibold text-zinc-900">{{ formatCompactCount(detail.work.collects) }}</div>
          </div>
          <div>
            <div class="text-xs text-zinc-400">分享</div>
            <div class="mt-1 text-xl font-semibold text-zinc-900">{{ formatCompactCount(detail.work.shares) }}</div>
          </div>
          <div>
            <div class="text-xs text-zinc-400">R 值（{{ detail.metric_unit_label || '同口径' }}）</div>
            <div
              class="mt-1 text-xl font-semibold font-mono"
              :class="
                detail.work.grade === 'T3'
                  ? 'text-red-600'
                  : detail.work.grade === 'T2'
                    ? 'text-orange-600'
                    : detail.work.grade === 'T1'
                      ? 'text-amber-700'
                      : 'text-zinc-900'
              "
            >
              {{ detail.work.r_value.toFixed(2) }}
            </div>
          </div>
          <div>
            <div class="text-xs text-zinc-400">M 值（赞粉比）</div>
            <div class="mt-1 text-xl font-semibold font-mono text-zinc-900">
              {{ detail.work.m_value.toFixed(2) }}
            </div>
          </div>
        </div>

        <!-- Embedded Evidence Freeze Bar -->
        <div class="rounded-xl bg-zinc-50 border border-zinc-200/70 p-4 space-y-2.5">
          <div class="flex items-center justify-between flex-wrap gap-2">
            <span class="text-xs font-medium text-zinc-500">评分快照（证据冻结）</span>
            <button
              v-if="detail.frozen_snapshot.sample?.samples?.length"
              type="button"
              class="text-xs text-zinc-500 hover:text-zinc-900"
              @click="showFrozenSamples = !showFrozenSamples"
            >
              {{ showFrozenSamples ? '收起冻结样本' : `展开冻结样本 (${detail.frozen_snapshot.sample.samples.length} 条)` }}
            </button>
          </div>

          <div v-if="detail.frozen_snapshot.is_frozen" class="flex items-center gap-6 flex-wrap text-xs text-zinc-600">
            <span>
              评分时基线：<strong class="text-zinc-900">{{ detail.frozen_snapshot.frozen_baseline }}</strong>
              <span class="text-zinc-400">（{{ detail.frozen_snapshot.frozen_metric_label }}）</span>
            </span>
            <span>
              评分时粉丝：<strong class="text-zinc-900">{{ formatCompactCount(detail.frozen_snapshot.frozen_followers) }}</strong>
            </span>
            <span>
              体量层：
              <span class="px-2 py-0.5 rounded bg-zinc-200/70 text-zinc-800 font-medium">
                {{ tierLabel(detail.frozen_snapshot.frozen_tier) }}
              </span>
            </span>
            <span>
              生命周期：
              <span class="px-2 py-0.5 rounded bg-white border border-zinc-200 text-zinc-700 font-medium">
                {{ detail.frozen_snapshot.life || '待判定' }}
              </span>
            </span>
            <span class="text-zinc-400">首次冻结：{{ formatDateTime(detail.frozen_snapshot.scored_at) }}</span>
          </div>
          <div v-else class="text-xs text-zinc-500">
            暂未冻结证据（需创作者有效粉丝数 &gt; 0 且当前核心指标非空后完成首次永久冻结）
          </div>

          <div
            v-if="showFrozenSamples && detail.frozen_snapshot.sample?.samples"
            class="pt-2 border-t border-zinc-200/70 grid grid-cols-2 sm:grid-cols-4 gap-2 text-[11px] text-zinc-500"
          >
            <div
              v-for="s in detail.frozen_snapshot.sample.samples"
              :key="s.platform_work_id"
              class="px-2.5 py-1.5 rounded bg-white border border-zinc-200/60 flex items-center justify-between"
            >
              <span class="truncate max-w-[110px]">{{ s.platform_work_id }}</span>
              <span class="font-mono text-zinc-800">{{ s.metric_value }}</span>
            </div>
          </div>
        </div>

        <!-- Lightweight Daily Snapshot Sparkbar (P1 enhancement) -->
        <div v-if="detail.snapshots.length > 1" class="pt-1 space-y-1.5">
          <div class="text-xs text-zinc-400">每日快照趋势（{{ detail.snapshots.length }} 天）</div>
          <div class="flex items-end gap-1.5 h-12">
            <div
              v-for="snap in detail.snapshots"
              :key="snap.snapshot_date"
              class="flex-1 bg-zinc-200 rounded-t transition-all"
              :style="{ height: `${Math.max(15, Math.round((snap.likes / maxSnapMetric) * 100))}%` }"
              :title="`${snap.snapshot_date}: 点赞 ${snap.likes}, R=${snap.r_value}`"
            />
          </div>
        </div>
      </div>

      <!-- Dual Tabs: L1 Fast Review & L2 Deep Analysis -->
      <div class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-5">
        <div class="flex items-center justify-between border-b border-zinc-100 pb-3 flex-wrap gap-3">
          <div class="flex items-center gap-6">
            <button
              type="button"
              class="text-sm pb-2 -mb-3.5 border-b-2 transition-colors"
              :class="
                activeTab === 'L1'
                  ? 'border-zinc-900 text-zinc-900 font-semibold'
                  : 'border-transparent text-zinc-400 hover:text-zinc-700'
              "
              @click="activeTab = 'L1'"
            >
              DeepSeek 快评 (L1)
            </button>
            <button
              type="button"
              class="text-sm pb-2 -mb-3.5 border-b-2 transition-colors"
              :class="
                activeTab === 'L2'
                  ? 'border-zinc-900 text-zinc-900 font-semibold'
                  : 'border-transparent text-zinc-400 hover:text-zinc-700'
              "
              @click="activeTab = 'L2'"
            >
              深度分析 (L2)
            </button>
          </div>

          <div class="flex items-center gap-2">
            <button
              v-if="activeTab === 'L1'"
              type="button"
              class="px-3 py-1 rounded-lg border border-zinc-200 text-xs text-zinc-700 hover:bg-zinc-50"
              @click="handleRunL1"
            >
              {{ detail.l1_analysis ? '重新生成 L1' : '手动触发 L1' }}
            </button>
            <template v-else>
              <button
                v-if="detail.l2_analysis"
                type="button"
                class="inline-flex items-center gap-1 px-3 py-1 rounded-lg bg-zinc-900 text-white text-xs hover:bg-zinc-800 disabled:opacity-50"
                :disabled="savingSop"
                @click="handleSaveToSop"
              >
                <Sparkles class="w-3 h-3" /> 沉淀到 SOP 库
              </button>
              <button
                type="button"
                class="px-3 py-1 rounded-lg border border-zinc-200 text-xs text-zinc-700 hover:bg-zinc-50"
                @click="handleEnqueueL2"
              >
                {{ detail.l2_analysis ? '重入 L2 队列' : '手动入队 L2' }}
              </button>
            </template>
          </div>
        </div>

        <!-- L1 Tab Content -->
        <div v-if="activeTab === 'L1'">
          <div v-if="detail.l1_analysis" class="space-y-4 text-sm">
            <div>
              <div class="text-xs text-zinc-400 mb-1">摘要</div>
              <p class="text-zinc-800 leading-relaxed">{{ detail.l1_analysis.result.summary }}</p>
            </div>

            <div>
              <div class="text-xs text-zinc-400 mb-1.5">爆款因素</div>
              <ul class="list-disc list-inside space-y-1 text-zinc-700">
                <li v-for="(factor, idx) in detail.l1_analysis.result.factors" :key="idx">{{ factor }}</li>
              </ul>
            </div>

            <div class="grid grid-cols-1 sm:grid-cols-2 gap-4 pt-1">
              <div>
                <div class="text-xs text-zinc-400 mb-1.5">置信度</div>
                <div class="flex items-center gap-3">
                  <div class="w-48 h-2 bg-zinc-100 rounded-full overflow-hidden">
                    <div
                      class="h-full bg-zinc-800 rounded-full"
                      :style="{ width: `${Math.round(detail.l1_analysis.result.confidence * 100)}%` }"
                    />
                  </div>
                  <span class="text-xs font-mono text-zinc-600">
                    {{ Math.round(detail.l1_analysis.result.confidence * 100) }}%
                  </span>
                </div>
              </div>
              <div>
                <div class="text-xs text-zinc-400 mb-1">生命周期判定（{{ detail.l1_analysis.result.life }}）</div>
                <p class="text-xs text-zinc-600">{{ detail.l1_analysis.result.life_reason }}</p>
              </div>
            </div>

            <div v-if="detail.l1_analysis.result.caveats.length">
              <div class="text-xs text-zinc-400 mb-1">注意事项</div>
              <ul class="list-disc list-inside space-y-1 text-xs text-zinc-500">
                <li v-for="(c, idx) in detail.l1_analysis.result.caveats" :key="idx">{{ c }}</li>
              </ul>
            </div>
          </div>

          <div v-else class="py-6 text-sm text-zinc-500">
            {{ detail.l1_state.message }}
          </div>
        </div>

        <!-- L2 Tab Content -->
        <div v-else>
          <div v-if="detail.l2_analysis" class="space-y-4 text-sm">
            <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div class="p-4 rounded-xl bg-zinc-50 border border-zinc-200/70 space-y-1">
                <div class="text-xs font-medium text-zinc-400">1. 开场钩子（Hook）</div>
                <p class="text-zinc-800 leading-relaxed">{{ detail.l2_analysis.result.hook }}</p>
              </div>
              <div class="p-4 rounded-xl bg-zinc-50 border border-zinc-200/70 space-y-1">
                <div class="text-xs font-medium text-zinc-400">2. 叙事结构（Structure）</div>
                <p class="text-zinc-800 leading-relaxed">{{ detail.l2_analysis.result.structure }}</p>
              </div>
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div class="p-4 rounded-xl bg-zinc-50 border border-zinc-200/70 space-y-1.5">
                <div class="text-xs font-medium text-zinc-400">3. 情绪与传播触发点（Triggers）</div>
                <p v-if="typeof detail.l2_analysis.result.triggers === 'string'" class="text-zinc-800">
                  {{ detail.l2_analysis.result.triggers }}
                </p>
                <div v-else class="flex flex-wrap gap-1.5">
                  <span
                    v-for="(tr, i) in detail.l2_analysis.result.triggers"
                    :key="i"
                    class="px-2 py-0.5 rounded bg-white border border-zinc-200 text-xs text-zinc-700"
                  >
                    {{ tr }}
                  </span>
                </div>
              </div>

              <div class="p-4 rounded-xl bg-zinc-50 border border-zinc-200/70 space-y-1.5">
                <div class="text-xs font-medium text-zinc-400">4. 可直接复用要素（Replicable Elements）</div>
                <p v-if="typeof detail.l2_analysis.result.replicable_elements === 'string'" class="text-zinc-800">
                  {{ detail.l2_analysis.result.replicable_elements }}
                </p>
                <ul v-else class="list-disc list-inside space-y-1 text-xs text-zinc-700">
                  <li v-for="(el, i) in detail.l2_analysis.result.replicable_elements" :key="i">{{ el }}</li>
                </ul>
              </div>
            </div>

            <div class="p-4 rounded-xl bg-zinc-50 border border-zinc-200/70 space-y-1">
              <div class="text-xs font-medium text-zinc-400">5. 不可复制背景（Non-Replicable Context）</div>
              <p class="text-xs text-zinc-600">{{ detail.l2_analysis.result.non_replicable_context }}</p>
            </div>
          </div>

          <div v-else class="py-6 text-sm text-zinc-500">
            {{ detail.l2_state.message }}
          </div>
        </div>
      </div>

      <!-- Transcript Card -->
      <div class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-4">
        <div class="flex items-center justify-between flex-wrap gap-2">
          <div class="flex items-center gap-2.5">
            <h2 class="text-base font-semibold text-zinc-900">逐字稿</h2>
            <span class="px-2 py-0.5 rounded bg-zinc-100 text-xs text-zinc-600">
              {{ detail.transcript_state.message }}
            </span>
          </div>

          <button
            v-if="detail.work.content_type === '视频'"
            type="button"
            class="px-3 py-1 rounded-lg border border-zinc-200 text-xs text-zinc-700 hover:bg-zinc-50"
            @click="handleExtractTranscript"
          >
            自动提取逐字稿
          </button>
        </div>

        <textarea
          v-model="manualTranscriptText"
          rows="7"
          placeholder="在此粘贴或精校逐字稿 / 图文笔记内容（手动保存后标记为人工稿，绝不会被后台自动 ASR 覆盖）..."
          class="w-full rounded-xl border border-zinc-200 p-3.5 text-sm text-zinc-800 leading-relaxed focus:outline-none focus:border-zinc-400"
          @input="transcriptDirty = true"
        />

        <div class="flex items-center justify-between">
          <span class="text-xs text-zinc-400">
            提示：保存人工逐字稿将自动将该作品标记为受保护研究资产。
          </span>
          <button
            type="button"
            class="px-4 py-1.5 rounded-lg bg-zinc-900 text-white text-xs font-medium hover:bg-zinc-800 disabled:opacity-50"
            :disabled="savingTranscript"
            @click="handleSaveTranscript"
          >
            {{ savingTranscript ? '保存中...' : '保存人工逐字稿' }}
          </button>
        </div>
      </div>
    </template>
  </div>
</template>
