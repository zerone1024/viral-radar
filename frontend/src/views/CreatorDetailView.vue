<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { ArrowLeft, RefreshCw } from 'lucide-vue-next'
import { apiClient } from '../api/client'
import type { CreatorDetailResponse } from '../api/types'
import CoverImage from '../components/CoverImage.vue'
import GradeBadge from '../components/GradeBadge.vue'
import PlatformBadge from '../components/PlatformBadge.vue'
import { formatCompactCount, formatRelativeTime, tierLabel } from '../utils/format'

const route = useRoute()
const detail = ref<CreatorDetailResponse | null>(null)
const loading = ref(true)
const scanning = ref(false)
const scanNotice = ref<{ tone: 'info' | 'success' | 'error'; text: string } | null>(null)
let disposed = false

const creatorId = computed(() => Number(route.params.id))

async function loadCreator(silent = false) {
  if (!creatorId.value) return
  if (!silent) loading.value = true
  try {
    detail.value = await apiClient.getCreatorDetail(creatorId.value)
  } finally {
    if (!silent) loading.value = false
  }
}

async function handleScan() {
  if (scanning.value || !creatorId.value) return
  scanning.value = true
  scanNotice.value = { tone: 'info', text: '正在后台抓取该账号数据，通常需要 5~15 秒，请稍候...' }
  try {
    const trig = await apiClient.triggerScan(`creator:${creatorId.value}`)
    const scanId = trig.scan_id
    for (let i = 0; i < 60; i += 1) {
      if (disposed) return
      await new Promise((resolve) => setTimeout(resolve, 1000))
      if (disposed) return
      const scans = await apiClient.listScans(15)
      const hit = scans.items.find((s) => Number(s.id) === Number(scanId))
      if (!hit || hit.status === 'pending' || hit.status === 'running') continue
      await loadCreator(true)
      if (hit.status === 'completed') {
        scanNotice.value = {
          tone: 'success',
          text: `扫描完成：已同步 ${hit.works_upserted ?? 0} 条作品，检出 ${hit.booms_found ?? 0} 条爆款`,
        }
      } else {
        const errs = Array.isArray(hit.error_details) ? hit.error_details : []
        const firstErr = errs[0]?.error || hit.status
        scanNotice.value = {
          tone: 'error',
          text: `扫描失败：${firstErr}（可重试）`,
        }
      }
      return
    }
    if (!disposed) {
      await loadCreator(true)
      scanNotice.value = { tone: 'info', text: '扫描仍在后台执行，请稍后刷新页面查看结果' }
    }
  } catch (err: any) {
    if (!disposed) {
      scanNotice.value = { tone: 'error', text: `触发扫描失败：${err?.message || '未知错误'}` }
    }
  } finally {
    if (!disposed) scanning.value = false
  }
}

const maxWorkLikes = computed(() => {
  if (!detail.value?.works.length) return 1
  return Math.max(...detail.value.works.slice(0, 20).map((w) => w.likes || 1), 1)
})

watch(() => route.params.id, () => {
  scanNotice.value = null
  loadCreator()
})
onMounted(() => loadCreator())
onUnmounted(() => {
  disposed = true
})
</script>

<template>
  <div class="space-y-6">
    <RouterLink to="/creators" class="inline-flex items-center gap-1.5 text-xs text-zinc-500 hover:text-zinc-900">
      <ArrowLeft class="w-3.5 h-3.5" /> 返回创作者列表
    </RouterLink>

    <div v-if="loading" class="bg-white rounded-2xl border border-zinc-200/80 p-10 text-center text-xs text-zinc-400">
      加载创作者档案...
    </div>

    <template v-else-if="detail">
      <!-- Profile & Current Baseline Card -->
      <div class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-5">
        <div class="flex items-start justify-between gap-4 flex-wrap">
          <div class="space-y-1.5">
            <div class="flex items-center gap-2.5 flex-wrap">
              <h1 class="text-lg font-semibold text-zinc-900">{{ detail.creator.name || detail.creator.platform_id }}</h1>
              <PlatformBadge :platform="detail.creator.platform" />
              <span v-if="detail.creator.is_demo" class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-500 text-xs">
                [演示]
              </span>
              <span class="px-2 py-0.5 rounded bg-zinc-100 text-zinc-700 text-xs">
                {{ tierLabel(detail.creator.tier) }}
              </span>
            </div>
            <div class="text-xs text-zinc-400 font-mono">ID: {{ detail.creator.platform_id }}</div>
          </div>

          <button
            type="button"
            class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs font-medium hover:bg-zinc-800 disabled:opacity-50"
            :disabled="scanning"
            @click="handleScan"
          >
            <RefreshCw class="w-3.5 h-3.5" :class="scanning ? 'animate-spin' : ''" />
            <span>{{ scanning ? '扫描中...' : '扫描该账号' }}</span>
          </button>
        </div>

        <div
          v-if="scanNotice"
          class="px-3.5 py-2.5 rounded-xl text-xs border"
          :class="
            scanNotice.tone === 'error'
              ? 'bg-red-50/70 border-red-200 text-red-700'
              : scanNotice.tone === 'success'
                ? 'bg-emerald-50/70 border-emerald-200 text-emerald-800'
                : 'bg-zinc-50 border-zinc-200 text-zinc-600'
          "
        >
          {{ scanNotice.text }}
        </div>

        <div class="grid grid-cols-2 sm:grid-cols-4 gap-4 pt-2 border-t border-zinc-100">
          <div>
            <div class="text-xs text-zinc-400">当前粉丝数</div>
            <div class="mt-1 text-lg font-semibold text-zinc-900">{{ formatCompactCount(detail.creator.followers) }}</div>
          </div>
          <div>
            <div class="text-xs text-zinc-400">当前滚动中位数基线（{{ detail.current_baseline.metric_name }}）</div>
            <div class="mt-1 text-lg font-semibold text-zinc-900">
              {{ detail.current_baseline.baseline }}
              <span v-if="detail.current_baseline.cold_start" class="text-[11px] font-normal text-zinc-400">
                (冷启动 n={{ detail.current_baseline.sample_count }})
              </span>
            </div>
          </div>
          <div>
            <div class="text-xs text-zinc-400">收录作品数</div>
            <div class="mt-1 text-lg font-semibold text-zinc-900">{{ detail.works.length }}</div>
          </div>
          <div>
            <div class="text-xs text-zinc-400">最近扫描</div>
            <div class="mt-1 text-sm text-zinc-600">{{ formatRelativeTime(detail.creator.last_scanned_at) }}</div>
          </div>
        </div>

        <!-- Lightweight Recent Works Breakout Bar Chart (P1) -->
        <div v-if="detail.works.length > 0" class="pt-2 space-y-1.5">
          <div class="text-xs text-zinc-400">近期作品指标断层分布（仅爆款分级上色）</div>
          <div class="flex items-end gap-1.5 h-14 bg-zinc-50 rounded-xl p-2 border border-zinc-100">
            <div
              v-for="w in detail.works.slice(0, 20)"
              :key="w.id"
              class="flex-1 rounded-t transition-all"
              :class="
                w.grade === 'T3'
                  ? 'bg-red-500'
                  : w.grade === 'T2'
                    ? 'bg-orange-500'
                    : w.grade === 'T1'
                      ? 'bg-amber-500'
                      : 'bg-zinc-300'
              "
              :style="{ height: `${Math.max(12, Math.round(((w.likes || 1) / maxWorkLikes) * 100))}%` }"
              :title="`${w.title}: R=${w.r_value}x (${w.grade})`"
            />
          </div>
        </div>
      </div>

      <!-- Daily Follower Snapshots -->
      <div v-if="detail.snapshots.length" class="bg-white rounded-2xl border border-zinc-200/80 p-5 space-y-3">
        <h2 class="text-sm font-semibold text-zinc-900">每日粉丝快照</h2>
        <div class="flex items-center gap-3 overflow-x-auto pb-1 text-xs">
          <div
            v-for="s in detail.snapshots"
            :key="s.id"
            class="px-3 py-2 rounded-xl bg-zinc-50 border border-zinc-200/70 shrink-0"
          >
            <div class="text-zinc-400">{{ s.snapshot_date }}</div>
            <div class="font-semibold text-zinc-900 mt-0.5">{{ formatCompactCount(s.followers) }}</div>
          </div>
        </div>
      </div>

      <!-- Works Under Creator -->
      <div class="space-y-3">
        <h2 class="text-sm font-semibold text-zinc-900">名下作品（{{ detail.works.length }}）</h2>
        <div class="bg-white rounded-2xl border border-zinc-200/80 divide-y divide-zinc-100">
          <div v-if="detail.works.length === 0" class="p-8 text-center text-xs text-zinc-400">暂无收录作品</div>
          <RouterLink
            v-for="w in detail.works"
            :key="w.id"
            :to="`/works/${w.id}`"
            class="flex items-center justify-between gap-4 p-4 hover:bg-zinc-50/80"
          >
            <div class="flex items-center gap-3.5 min-w-0">
              <CoverImage :work-id="w.id" :alt="w.title" size-class="w-11 h-14" />
              <div class="min-w-0 space-y-1">
                <div class="text-sm font-medium text-zinc-900 truncate">{{ w.title || '无标题作品' }}</div>
                <div class="text-xs text-zinc-400 flex items-center gap-3">
                  <span>{{ w.content_type }}</span>
                  <span>赞 {{ formatCompactCount(w.likes) }}</span>
                  <span v-if="w.platform === 'youtube'">播 {{ formatCompactCount(w.views) }}</span>
                  <span>{{ formatRelativeTime(w.create_time) }}</span>
                </div>
              </div>
            </div>

            <div class="flex items-center gap-2 shrink-0">
              <GradeBadge :grade="w.grade" />
              <span class="px-2 py-0.5 rounded bg-zinc-100 text-zinc-700 text-xs font-mono">
                R×{{ w.r_value.toFixed(1) }}
              </span>
            </div>
          </RouterLink>
        </div>
      </div>
    </template>
  </div>
</template>
