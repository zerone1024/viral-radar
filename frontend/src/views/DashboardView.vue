<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { Bookmark, Heart, MessageCircle, RefreshCw, Share2 } from 'lucide-vue-next'
import { apiClient } from '../api/client'
import type { DashboardResponse } from '../api/types'
import CoverImage from '../components/CoverImage.vue'
import EmptyStateCard from '../components/EmptyStateCard.vue'
import GradeBadge from '../components/GradeBadge.vue'
import PlatformBadge from '../components/PlatformBadge.vue'
import { formatCompactCount, formatRelativeTime, platformLabel } from '../utils/format'

const loading = ref(true)
const scanning = ref(false)
const seeding = ref(false)
const includeDemo = ref(true)
const errorMsg = ref('')
const scanNotice = ref<{ tone: 'info' | 'success' | 'error'; text: string } | null>(null)
const data = ref<DashboardResponse | null>(null)
let disposed = false

async function loadDashboard(silent = false) {
  if (!silent) loading.value = true
  errorMsg.value = ''
  try {
    data.value = await apiClient.getDashboard(includeDemo.value)
  } catch (err: any) {
    errorMsg.value = err?.message || '加载仪表盘失败'
  } finally {
    if (!silent) loading.value = false
  }
}

async function handleTriggerScan() {
  if (scanning.value) return
  scanning.value = true
  errorMsg.value = ''
  scanNotice.value = { tone: 'info', text: '正在后台扫描全部创作者，请稍候...' }
  try {
    const trig = await apiClient.triggerScan('all')
    const scanId = trig.scan_id
    for (let i = 0; i < 90; i += 1) {
      if (disposed) return
      await new Promise((resolve) => setTimeout(resolve, 1000))
      if (disposed) return
      const scans = await apiClient.listScans(15)
      const hit = scans.items.find((s) => Number(s.id) === Number(scanId))
      if (!hit || hit.status === 'pending' || hit.status === 'running') continue
      await loadDashboard(true)
      if (hit.status === 'completed') {
        scanNotice.value = {
          tone: 'success',
          text: `全量扫描完成：成功 ${hit.success_count ?? 0}/${hit.total_creators ?? 0} 个账号，同步 ${hit.works_upserted ?? 0} 条作品，检出 ${hit.booms_found ?? 0} 条爆款`,
        }
      } else {
        const errs = Array.isArray(hit.error_details) ? hit.error_details : []
        const firstErr = errs[0]?.error || hit.status
        scanNotice.value = {
          tone: 'error',
          text: `扫描结束（${hit.status}）：${firstErr}`,
        }
      }
      return
    }
    if (!disposed) {
      await loadDashboard(true)
      scanNotice.value = { tone: 'info', text: '扫描仍在后台执行，请稍后刷新查看' }
    }
  } catch (err: any) {
    if (!disposed) {
      errorMsg.value = err?.message || '触发扫描失败'
      scanNotice.value = null
    }
  } finally {
    if (!disposed) scanning.value = false
  }
}

async function handleLoadDemo() {
  seeding.value = true
  try {
    await apiClient.loadDemoData()
    await loadDashboard()
  } catch (err: any) {
    errorMsg.value = err?.message || '加载演示数据失败'
  } finally {
    seeding.value = false
  }
}

onMounted(() => loadDashboard())
onUnmounted(() => {
  disposed = true
})
</script>

<template>
  <div class="space-y-7">
    <!-- Top Header & Health Status Capsule -->
    <div class="flex items-center justify-between gap-4 flex-wrap">
      <h1 class="text-xl font-semibold text-zinc-900">仪表盘</h1>

      <div class="flex items-center gap-3 flex-wrap">
        <label class="inline-flex items-center gap-1.5 text-xs text-zinc-500 cursor-pointer select-none">
          <input
            v-model="includeDemo"
            type="checkbox"
            class="rounded border-zinc-300 text-zinc-900 focus:ring-zinc-400"
            @change="() => loadDashboard()"
          />
          <span>含演示数据</span>
        </label>

        <div
          v-if="data"
          class="inline-flex items-center gap-2 px-3 py-1 rounded-full text-xs border"
          :class="
            data.health.status === 'error'
              ? 'bg-red-50/70 border-red-200 text-red-700'
              : data.health.status === 'warning' || data.health.l1_quota_exhausted || data.health.l1_restore_hold
                ? 'bg-amber-50/70 border-amber-200 text-amber-800'
                : 'bg-zinc-100 border-zinc-200 text-zinc-700'
          "
        >
          <span
            class="w-1.5 h-1.5 rounded-full"
            :class="
              data.health.status === 'error'
                ? 'bg-red-500'
                : data.health.status === 'warning' || data.health.l1_quota_exhausted || data.health.l1_restore_hold
                  ? 'bg-amber-500'
                  : 'bg-zinc-500'
            "
          />
          <span>{{ data.health.message }}</span>
          <span v-if="data.health.latest_scan?.finished_at" class="text-zinc-400">
            {{ formatRelativeTime(data.health.latest_scan.finished_at) }}
          </span>
          <span v-if="data.health.l1_restore_hold" class="font-medium">· 恢复保护冻结中</span>
          <span v-else-if="data.health.l1_quota_exhausted" class="font-medium">· 今日 L1 额度已满</span>
        </div>

        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-zinc-900 text-white hover:bg-zinc-800 disabled:opacity-50"
          :disabled="scanning"
          @click="handleTriggerScan"
        >
          <RefreshCw class="w-3.5 h-3.5" :class="scanning ? 'animate-spin' : ''" />
          <span>{{ scanning ? '扫描中...' : '立即扫描' }}</span>
        </button>
      </div>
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

    <div v-if="errorMsg" class="p-3 rounded-xl bg-zinc-100 border border-zinc-300 text-xs text-zinc-700">
      {{ errorMsg }}
    </div>

    <template v-if="data">
      <!-- Three Platform Overview Cards -->
      <div class="grid grid-cols-1 md:grid-cols-3 gap-5">
        <div
          v-for="p in data.platforms"
          :key="p.platform"
          class="bg-white rounded-2xl border border-zinc-200/80 p-5 space-y-4 shadow-[0_1px_2px_rgba(0,0,0,0.02)]"
        >
          <div class="flex items-center justify-between">
            <span class="text-sm font-semibold text-zinc-900">{{ platformLabel(p.platform) }}</span>
            <span class="text-xs text-zinc-400">{{ p.platform.toUpperCase() }}</span>
          </div>

          <div class="grid grid-cols-2 gap-y-3.5 gap-x-4">
            <div>
              <div class="text-xs text-zinc-400">创作者</div>
              <div class="mt-0.5 text-base font-semibold text-zinc-900">
                {{ p.active_creators }}
                <span class="text-xs font-normal text-zinc-400">/ {{ p.total_creators }}</span>
              </div>
            </div>
            <div>
              <div class="text-xs text-zinc-400">作品</div>
              <div class="mt-0.5 text-base font-semibold text-zinc-900">
                {{ p.total_works.toLocaleString() }}
              </div>
            </div>
            <div>
              <div class="text-xs text-zinc-400">爆款</div>
              <div class="mt-0.5 text-base font-semibold text-zinc-900">{{ p.total_booms }}</div>
            </div>
            <div>
              <div class="text-xs text-zinc-400">扫描</div>
              <div class="mt-0.5 text-xs text-zinc-500">{{ formatRelativeTime(p.last_scanned_at) }}</div>
            </div>
          </div>
        </div>
      </div>

      <!-- Global Summary Bar -->
      <div class="flex items-center gap-6 flex-wrap text-xs text-zinc-500 px-1">
        <div>
          创作者 <strong class="text-zinc-900 font-semibold">{{ data.summary.total_creators }}</strong>
        </div>
        <div>
          作品 <strong class="text-zinc-900 font-semibold">{{ data.summary.total_works.toLocaleString() }}</strong>
        </div>
        <div>
          爆款 <strong class="text-zinc-900 font-semibold">{{ data.summary.total_booms }}</strong>
        </div>
        <div>
          SOP 模式 <strong class="text-zinc-900 font-semibold">{{ data.summary.total_sops }}</strong>
        </div>
        <div>
          本周 <strong class="text-zinc-900 font-semibold">+{{ data.summary.booms_this_week }}</strong>
        </div>
      </div>

      <!-- Empty State Onboarding Card -->
      <EmptyStateCard
        v-if="data.summary.total_creators === 0 && data.summary.total_works === 0"
        title="观测站尚无数据"
        description="你可以一键加载内置演示数据集体验完整三信号评分、L1/L2 归因与 SOP 模式库，或直接添加真实对标创作者。"
      >
        <button
          type="button"
          class="px-4 py-2 rounded-lg text-sm font-medium bg-zinc-900 text-white hover:bg-zinc-800 disabled:opacity-50"
          :disabled="seeding"
          @click="handleLoadDemo"
        >
          {{ seeding ? '加载中...' : '一键加载演示数据' }}
        </button>
        <RouterLink
          to="/creators"
          class="px-4 py-2 rounded-lg text-sm font-medium border border-zinc-300 text-zinc-700 hover:bg-zinc-100"
        >
          添加对标创作者
        </RouterLink>
      </EmptyStateCard>

      <!-- Recent Booms List -->
      <section v-else class="space-y-3">
        <div class="flex items-center justify-between">
          <h2 class="text-sm font-semibold text-zinc-900">最近爆款</h2>
          <RouterLink to="/boom" class="text-xs text-zinc-500 hover:text-zinc-900">查看全部 →</RouterLink>
        </div>

        <div class="bg-white rounded-2xl border border-zinc-200/80 divide-y divide-zinc-100">
          <div v-if="data.recent_booms.length === 0" class="p-8 text-center text-sm text-zinc-400">
            暂无达到 T1 / T2 / T3 门槛的爆款作品
          </div>

          <RouterLink
            v-for="item in data.recent_booms"
            :key="item.id"
            :to="`/works/${item.id}`"
            class="flex items-center justify-between gap-4 p-4 hover:bg-zinc-50/80 transition-colors"
          >
            <div class="flex items-center gap-3.5 min-w-0">
              <CoverImage :work-id="item.id" :alt="item.title" size-class="w-11 h-14" />
              <div class="min-w-0 space-y-1">
                <div class="flex items-center gap-2 text-xs text-zinc-500">
                  <span class="truncate max-w-[160px]">{{ item.author_name_snapshot || '未知作者' }}</span>
                  <PlatformBadge :platform="item.platform" />
                  <span v-if="item.is_demo" class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-500 text-[11px]">
                    [演示]
                  </span>
                  <span v-if="item.life" class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-600 text-[11px]">
                    {{ item.life }}
                  </span>
                </div>
                <div class="text-sm font-medium text-zinc-900 truncate">{{ item.title || '无标题作品' }}</div>
                <div class="flex items-center gap-3.5 text-xs text-zinc-400">
                  <span class="inline-flex items-center gap-1">
                    <Heart class="w-3 h-3" /> {{ formatCompactCount(item.likes) }}
                  </span>
                  <span class="inline-flex items-center gap-1">
                    <MessageCircle class="w-3 h-3" /> {{ formatCompactCount(item.comments) }}
                  </span>
                  <span v-if="item.platform === 'youtube'" class="inline-flex items-center gap-1">
                    播放 {{ formatCompactCount(item.views) }}
                  </span>
                  <span v-else class="inline-flex items-center gap-1">
                    <Bookmark class="w-3 h-3" /> {{ formatCompactCount(item.collects) }}
                  </span>
                  <span class="inline-flex items-center gap-1">
                    <Share2 class="w-3 h-3" /> {{ formatCompactCount(item.shares) }}
                  </span>
                  <span>{{ formatRelativeTime(item.create_time) }}</span>
                </div>
              </div>
            </div>

            <div class="flex items-center gap-2 shrink-0">
              <GradeBadge :grade="item.grade" />
              <span class="px-2 py-0.5 rounded bg-zinc-100 text-zinc-700 text-xs font-mono">
                R×{{ item.r_value.toFixed(1) }}
              </span>
            </div>
          </RouterLink>
        </div>
      </section>
    </template>
  </div>
</template>
