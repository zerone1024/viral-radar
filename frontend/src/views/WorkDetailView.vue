<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { ArrowLeft, Check, Copy, ExternalLink, Loader2, Sparkles } from 'lucide-vue-next'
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
const regrading = ref(false)
const runningL1 = ref(false)
const runningL2 = ref(false)
const extractingTranscript = ref(false)
const copiedMarkdown = ref(false)
const l1Banner = ref<{ tone: 'info' | 'success' | 'error'; text: string } | null>(null)
const l2Banner = ref<{ tone: 'info' | 'success' | 'error'; text: string } | null>(null)
const transcriptBanner = ref<{ tone: 'info' | 'success' | 'error'; text: string } | null>(null)
let latestLoadSeq = 0
let disposed = false

const workId = computed(() => Number(route.params.id))

const isL1Busy = computed(() => {
  const qst = detail.value?.l1_state?.queue?.status
  return runningL1.value || qst === 'pending' || qst === 'processing'
})
const isL2Busy = computed(() => {
  const qst = detail.value?.l2_state?.queue?.status
  return runningL2.value || qst === 'pending' || qst === 'processing'
})
const isTranscriptBusy = computed(() => {
  const qst = detail.value?.transcript_state?.queue?.status
  const tst = detail.value?.transcript?.status
  return extractingTranscript.value || qst === 'pending' || qst === 'processing' || tst === 'processing'
})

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
    l1Banner.value = null
    l2Banner.value = null
    transcriptBanner.value = null
    runningL1.value = false
    runningL2.value = false
    extractingTranscript.value = false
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
onUnmounted(() => {
  disposed = true
})

function notify(msg: string) {
  statusToast.value = msg
  setTimeout(() => {
    if (statusToast.value === msg) statusToast.value = ''
  }, 4000)
}

async function handleRegrade() {
  const targetId = loadedWorkId.value
  if (!targetId || targetId !== workId.value || regrading.value) return
  regrading.value = true
  try {
    const res = await apiClient.regradeWork(targetId)
    if (workId.value === targetId && res.work.id === targetId) {
      detail.value = res
      loadedWorkId.value = res.work.id
      notify('已基于冻结分母重新判定当前等级')
    }
  } catch (err: any) {
    if (workId.value === targetId) notify(`重判失败: ${err?.message}`)
  } finally {
    regrading.value = false
  }
}

async function pollAnalysisResult(
  targetId: number,
  level: 'L1' | 'L2',
  expectAutoTranscript = false,
  prevUpdatedAt: string | null = null
) {
  let announcedTranscript = !expectAutoTranscript
  try {
    for (let i = 0; i < 90; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 1500))
      if (disposed || workId.value !== targetId) return
      await loadDetail(true)
      const d = detail.value
      if (!d || d.work.id !== targetId) return

      if (level === 'L2' && !announcedTranscript) {
        const tst = d.transcript?.status
        if (tst === 'completed' && d.transcript?.content) {
          announcedTranscript = true
          if (!transcriptDirty.value) {
            manualTranscriptText.value = d.transcript.content
          }
          transcriptBanner.value = { tone: 'success', text: '逐字稿已自动提取并回填保存！' }
          l2Banner.value = { tone: 'info', text: '逐字稿已提取完成，正在结合全文执行 DeepSeek L2 深度拆解...' }
          notify('逐字稿已自动提取并保存，正在执行 DeepSeek L2 拆解...')
        } else if (tst === 'failed' || tst === 'skipped_unconfigured') {
          announcedTranscript = true
          transcriptBanner.value = {
            tone: 'error',
            text: `逐字稿未能自动提取（${d.transcript?.error_message || tst}），L2 将基于标题与数据继续拆解`,
          }
        }
      }

      const q = level === 'L1' ? d.l1_state?.queue : d.l2_state?.queue
      const analysisObj = level === 'L1' ? d.l1_analysis : d.l2_analysis
      const updatedChanged = !prevUpdatedAt || (analysisObj?.updated_at && analysisObj.updated_at !== prevUpdatedAt)
      if (analysisObj && (!q || q.status === 'completed') && (updatedChanged || i >= 2)) {
        const doneMsg = level === 'L1' ? 'DeepSeek L1 快评已生成并更新！' : 'DeepSeek L2 深度拆解已完成并同步至页面！'
        if (level === 'L1') l1Banner.value = { tone: 'success', text: doneMsg }
        else l2Banner.value = { tone: 'success', text: doneMsg }
        notify(doneMsg)
        return
      }
      if (q && (q.status === 'failed' || q.status === 'cancelled')) {
        const failMsg = `${level} 分析未完成（${q.status}${q.error_message ? `: ${q.error_message}` : ''}）`
        if (level === 'L1') l1Banner.value = { tone: 'error', text: failMsg }
        else l2Banner.value = { tone: 'error', text: failMsg }
        notify(failMsg)
        return
      }
    }
    const timeoutMsg = `${level} 仍在后台队列执行中，请稍后刷新查看最新结果`
    if (level === 'L1') l1Banner.value = { tone: 'info', text: timeoutMsg }
    else l2Banner.value = { tone: 'info', text: timeoutMsg }
  } finally {
    if (level === 'L1') runningL1.value = false
    else runningL2.value = false
  }
}

async function handleRunL1() {
  const targetId = loadedWorkId.value
  if (!targetId || targetId !== workId.value || isL1Busy.value) return
  runningL1.value = true
  const prevUpdated = detail.value?.l1_analysis?.updated_at || null
  l1Banner.value = { tone: 'info', text: '正在提交 DeepSeek 生成 L1 快评，请稍候（约 3~8 秒）...' }
  try {
    await apiClient.triggerWorkL1(targetId)
    if (workId.value === targetId) {
      notify('L1 快评已提交 DeepSeek，正在生成...')
      await loadDetail(true)
      void pollAnalysisResult(targetId, 'L1', false, prevUpdated)
    } else {
      runningL1.value = false
    }
  } catch (err: any) {
    runningL1.value = false
    if (workId.value === targetId) {
      const msg = `L1 触发受阻 (${err?.status || ''}): ${err?.message}`
      l1Banner.value = { tone: 'error', text: msg }
      notify(msg)
      await loadDetail(true)
    }
  }
}

async function handleEnqueueL2() {
  const targetId = loadedWorkId.value
  if (!targetId || targetId !== workId.value || isL2Busy.value) return
  runningL2.value = true
  const prevUpdated = detail.value?.l2_analysis?.updated_at || null
  l2Banner.value = { tone: 'info', text: '正在提交 L2 深度拆解任务...' }
  try {
    const res = await apiClient.triggerWorkL2(targetId)
    if (workId.value === targetId) {
      const autoTr = Boolean(res?.transcript_auto_triggered)
      const msg = autoTr
        ? '正在自动提取视频逐字稿并保存，随后立即结合全文执行 DeepSeek L2 深度拆解（约 20~45 秒）...'
        : 'L2 深度拆解任务已入队，正在结合逐字稿执行 DeepSeek 拆解（约 8~20 秒）...'
      l2Banner.value = { tone: 'info', text: msg }
      if (autoTr) {
        transcriptBanner.value = { tone: 'info', text: 'L2 已联动触发逐字稿提取，完成后将自动填充到下方文本框...' }
      }
      notify(msg)
      await loadDetail(true)
      void pollAnalysisResult(targetId, 'L2', autoTr, prevUpdated)
    } else {
      runningL2.value = false
    }
  } catch (err: any) {
    runningL2.value = false
    if (workId.value === targetId) {
      const msg = `L2 入队失败: ${err?.message}`
      l2Banner.value = { tone: 'error', text: msg }
      notify(msg)
    }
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

async function pollTranscriptResult(targetId: number, prevUpdatedAt: string | null = null) {
  try {
    for (let i = 0; i < 60; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 2000))
      if (disposed || workId.value !== targetId) return
      await loadDetail(false)
      const tr = detail.value?.transcript
      const qst = detail.value?.transcript_state?.queue?.status
      const st = tr?.status
      const updatedChanged = !prevUpdatedAt || (tr?.updated_at && tr.updated_at !== prevUpdatedAt)
      if (st === 'completed' && (!qst || qst === 'completed') && (updatedChanged || i >= 2)) {
        transcriptBanner.value = { tone: 'success', text: `逐字稿提取完成（共 ${tr?.content?.length || 0} 字），已自动填充并保存！` }
        notify('逐字稿自动提取完成！')
        return
      }
      if (st === 'failed' || st === 'skipped_unconfigured') {
        const err = tr?.error_message || st
        transcriptBanner.value = { tone: 'error', text: `逐字稿提取未完成：${err}` }
        notify(`逐字稿提取未完成（${err}）`)
        return
      }
      if (st === 'not_applicable') {
        transcriptBanner.value = { tone: 'info', text: '纯图文作品无需语音转文字' }
        notify('纯图文作品无需语音转文字')
        return
      }
    }
    transcriptBanner.value = { tone: 'info', text: '逐字稿仍在后台转写中，请稍后刷新查看' }
  } finally {
    extractingTranscript.value = false
  }
}

async function handleExtractTranscript() {
  const targetId = loadedWorkId.value
  if (!targetId || targetId !== workId.value || isTranscriptBusy.value) return
  extractingTranscript.value = true
  const prevUpdated = detail.value?.transcript?.updated_at || null
  transcriptBanner.value = { tone: 'info', text: '正在调用云端/本机 ASR 语音转写，请稍候（通常需要 10~35 秒）...' }
  try {
    await apiClient.triggerTranscriptExtract(targetId, false)
    if (workId.value === targetId) {
      transcriptDirty.value = false
      notify('已触发逐字稿提取，正在高精度转写中...')
      await loadDetail(true)
      void pollTranscriptResult(targetId, prevUpdated)
    } else {
      extractingTranscript.value = false
    }
  } catch (err: any) {
    extractingTranscript.value = false
    if (workId.value === targetId) {
      const msg = `触发提取失败: ${err?.message}`
      transcriptBanner.value = { tone: 'error', text: msg }
      notify(msg)
    }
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
  copiedMarkdown.value = true
  setTimeout(() => {
    copiedMarkdown.value = false
  }, 2000)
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
          class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-zinc-200 bg-white text-xs text-zinc-700 hover:bg-zinc-50 transition-colors"
          @click="handleCopyMarkdown"
        >
          <Check v-if="copiedMarkdown" class="w-3.5 h-3.5 text-emerald-600" />
          <Copy v-else class="w-3.5 h-3.5" />
          <span>{{ copiedMarkdown ? '已复制 Markdown' : '导出 Markdown' }}</span>
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-zinc-200 bg-white text-xs text-zinc-700 hover:bg-zinc-50 disabled:opacity-50"
          :disabled="regrading"
          @click="handleRegrade"
        >
          <Loader2 v-if="regrading" class="w-3.5 h-3.5 animate-spin" />
          <span>{{ regrading ? '重判中...' : '重判等级' }}</span>
        </button>
      </div>
    </div>

    <div
      v-if="statusToast"
      class="fixed bottom-5 right-5 z-50 max-w-md px-4 py-2.5 rounded-xl bg-zinc-900 text-white text-xs shadow-lg border border-zinc-700/60"
    >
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
              class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-zinc-200 text-xs text-zinc-700 hover:bg-zinc-50 disabled:opacity-50"
              :disabled="isL1Busy"
              @click="handleRunL1"
            >
              <Loader2 v-if="isL1Busy" class="w-3.5 h-3.5 animate-spin" />
              <span>{{ isL1Busy ? 'L1 分析中...' : detail.l1_analysis ? '重新生成 L1' : '手动触发 L1' }}</span>
            </button>
            <template v-else>
              <button
                v-if="detail.l2_analysis"
                type="button"
                class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-zinc-900 text-white text-xs hover:bg-zinc-800 disabled:opacity-50"
                :disabled="savingSop"
                @click="handleSaveToSop"
              >
                <Loader2 v-if="savingSop" class="w-3 h-3 animate-spin" />
                <Sparkles v-else class="w-3 h-3" />
                <span>{{ savingSop ? '沉淀中...' : '沉淀到 SOP 库' }}</span>
              </button>
              <button
                type="button"
                class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-zinc-200 text-xs text-zinc-700 hover:bg-zinc-50 disabled:opacity-50"
                :disabled="isL2Busy"
                @click="handleEnqueueL2"
              >
                <Loader2 v-if="isL2Busy" class="w-3.5 h-3.5 animate-spin" />
                <span>{{ isL2Busy ? 'L2 分析中...' : detail.l2_analysis ? '重入 L2 队列' : '手动入队 L2' }}</span>
              </button>
            </template>
          </div>
        </div>

        <!-- Inline L1 / L2 live status bar right inside the analysis card -->
        <div
          v-if="activeTab === 'L1' && (l1Banner || isL1Busy)"
          class="flex items-center gap-2 px-3.5 py-2.5 rounded-xl text-xs border"
          :class="
            l1Banner?.tone === 'error'
              ? 'bg-red-50/70 border-red-200 text-red-700'
              : l1Banner?.tone === 'success' && !isL1Busy
                ? 'bg-emerald-50/70 border-emerald-200 text-emerald-800'
                : 'bg-zinc-50 border-zinc-200 text-zinc-700'
          "
        >
          <Loader2 v-if="isL1Busy" class="w-3.5 h-3.5 animate-spin shrink-0" />
          <span>{{ l1Banner?.text || 'DeepSeek L1 快评正在后台生成，完成后自动刷新...' }}</span>
        </div>
        <div
          v-if="activeTab === 'L2' && (l2Banner || isL2Busy)"
          class="flex items-center gap-2 px-3.5 py-2.5 rounded-xl text-xs border"
          :class="
            l2Banner?.tone === 'error'
              ? 'bg-red-50/70 border-red-200 text-red-700'
              : l2Banner?.tone === 'success' && !isL2Busy
                ? 'bg-emerald-50/70 border-emerald-200 text-emerald-800'
                : 'bg-zinc-50 border-zinc-200 text-zinc-700'
          "
        >
          <Loader2 v-if="isL2Busy" class="w-3.5 h-3.5 animate-spin shrink-0" />
          <span>{{ l2Banner?.text || 'DeepSeek L2 深度拆解正在后台执行，完成后自动刷新...' }}</span>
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
            class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-zinc-200 text-xs text-zinc-700 hover:bg-zinc-50 disabled:opacity-50"
            :disabled="isTranscriptBusy"
            @click="handleExtractTranscript"
          >
            <Loader2 v-if="isTranscriptBusy" class="w-3.5 h-3.5 animate-spin" />
            <span>{{ isTranscriptBusy ? '逐字稿提取中...' : '自动提取逐字稿' }}</span>
          </button>
        </div>

        <div
          v-if="transcriptBanner || isTranscriptBusy"
          class="flex items-center gap-2 px-3.5 py-2.5 rounded-xl text-xs border"
          :class="
            transcriptBanner?.tone === 'error'
              ? 'bg-red-50/70 border-red-200 text-red-700'
              : transcriptBanner?.tone === 'success' && !isTranscriptBusy
                ? 'bg-emerald-50/70 border-emerald-200 text-emerald-800'
                : 'bg-zinc-50 border-zinc-200 text-zinc-700'
          "
        >
          <Loader2 v-if="isTranscriptBusy" class="w-3.5 h-3.5 animate-spin shrink-0" />
          <span>{{ transcriptBanner?.text || '后台正在调用 ASR 提取视频逐字稿，完成后将自动填充下方文本框...' }}</span>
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
