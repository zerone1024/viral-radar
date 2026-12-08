<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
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

const creatorId = computed(() => Number(route.params.id))

async function loadCreator() {
  if (!creatorId.value) return
  loading.value = true
  try {
    detail.value = await apiClient.getCreatorDetail(creatorId.value)
  } finally {
    loading.value = false
  }
}

async function handleScan() {
  scanning.value = true
  try {
    await apiClient.triggerScan(`creator:${creatorId.value}`)
    setTimeout(loadCreator, 700)
  } finally {
    scanning.value = false
  }
}

const maxWorkLikes = computed(() => {
  if (!detail.value?.works.length) return 1
  return Math.max(...detail.value.works.slice(0, 20).map((w) => w.likes || 1), 1)
})

watch(() => route.params.id, loadCreator)
onMounted(loadCreator)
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
            <span>扫描该账号</span>
          </button>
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
