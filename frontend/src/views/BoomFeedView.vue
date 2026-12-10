<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { Bookmark, Heart, Loader2, MessageCircle, Search, Share2 } from 'lucide-vue-next'
import { apiClient } from '../api/client'
import type { WorkItem } from '../api/types'
import CoverImage from '../components/CoverImage.vue'
import GradeBadge from '../components/GradeBadge.vue'
import PlatformBadge from '../components/PlatformBadge.vue'
import { formatCompactCount, formatRelativeTime } from '../utils/format'

const loading = ref(false)
const items = ref<WorkItem[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)

const gradeFilter = ref('T3,T2,T1')
const platformFilter = ref('')
const lifeFilter = ref('')
const includeDemo = ref(true)
const keyword = ref('')
const sortBy = ref('create_time')

async function fetchWorks(resetPage = false) {
  if (resetPage) page.value = 1
  loading.value = true
  try {
    const res = await apiClient.listWorks({
      platform: platformFilter.value || undefined,
      grade: gradeFilter.value === 'ALL' ? undefined : gradeFilter.value,
      life: lifeFilter.value || undefined,
      include_demo: includeDemo.value,
      q: keyword.value.trim() || undefined,
      sort_by: sortBy.value,
      sort_order: 'desc',
      page: page.value,
      page_size: pageSize.value,
    })
    items.value = res.items
    total.value = res.total
  } finally {
    loading.value = false
  }
}

function changePage(delta: number) {
  const next = page.value + delta
  if (next < 1 || (next - 1) * pageSize.value >= total.value) return
  page.value = next
  fetchWorks(false)
}

onMounted(() => fetchWorks(false))
</script>

<template>
  <div class="space-y-6">
    <div class="flex items-center justify-between flex-wrap gap-3">
      <div>
        <h1 class="text-xl font-semibold text-zinc-900">爆款流</h1>
        <p class="text-xs text-zinc-500 mt-0.5">按三信号分级、平台与生命周期检索作品（共 {{ total }} 条）</p>
      </div>

      <label class="inline-flex items-center gap-1.5 text-xs text-zinc-600 cursor-pointer select-none">
        <input
          v-model="includeDemo"
          type="checkbox"
          class="rounded border-zinc-300 text-zinc-900"
          @change="fetchWorks(true)"
        />
        <span>含演示数据</span>
      </label>
    </div>

    <!-- Filter Bar -->
    <div class="bg-white rounded-2xl border border-zinc-200/80 p-4 flex flex-wrap items-center gap-3">
      <select
        v-model="gradeFilter"
        class="px-3 py-1.5 rounded-lg border border-zinc-200 text-xs bg-white text-zinc-700"
        @change="fetchWorks(true)"
      >
        <option value="T3,T2,T1">全部爆款 (T1~T3)</option>
        <option value="T3">T3 · 现象级</option>
        <option value="T2">T2 · 爆款</option>
        <option value="T1">T1 · 小爆</option>
        <option value="low_quality">低质爆款</option>
        <option value="ordinary">普通作品</option>
        <option value="ALL">全部等级</option>
      </select>

      <select
        v-model="platformFilter"
        class="px-3 py-1.5 rounded-lg border border-zinc-200 text-xs bg-white text-zinc-700"
        @change="fetchWorks(true)"
      >
        <option value="">全部平台</option>
        <option value="douyin">抖音</option>
        <option value="xhs">小红书</option>
        <option value="youtube">YouTube</option>
      </select>

      <select
        v-model="lifeFilter"
        class="px-3 py-1.5 rounded-lg border border-zinc-200 text-xs bg-white text-zinc-700"
        @change="fetchWorks(true)"
      >
        <option value="">全部生命周期</option>
        <option value="长青">长青</option>
        <option value="时效">时效</option>
      </select>

      <select
        v-model="sortBy"
        class="px-3 py-1.5 rounded-lg border border-zinc-200 text-xs bg-white text-zinc-700"
        @change="fetchWorks(true)"
      >
        <option value="create_time">按发布时间排序</option>
        <option value="r_value">按 R 倍数排序</option>
        <option value="m_value">按 M 赞粉比排序</option>
        <option value="likes">按点赞数排序</option>
      </select>

      <div class="relative flex-1 min-w-[200px]">
        <Search class="w-3.5 h-3.5 text-zinc-400 absolute left-3 top-1/2 -translate-y-1/2" />
        <input
          v-model="keyword"
          type="text"
          placeholder="搜索标题或创作者..."
          class="w-full pl-8 pr-3 py-1.5 rounded-lg border border-zinc-200 text-xs text-zinc-800"
          @keyup.enter="fetchWorks(true)"
        />
      </div>

      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs font-medium hover:bg-zinc-800 disabled:opacity-50"
        :disabled="loading"
        @click="fetchWorks(true)"
      >
        <Loader2 v-if="loading" class="w-3.5 h-3.5 animate-spin" />
        <span>{{ loading ? '筛选中...' : '筛选' }}</span>
      </button>
    </div>

    <!-- List -->
    <div class="bg-white rounded-2xl border border-zinc-200/80 divide-y divide-zinc-100">
      <div v-if="loading" class="p-10 text-center text-xs text-zinc-400">正在加载作品列表...</div>
      <div v-else-if="items.length === 0" class="p-10 text-center text-sm text-zinc-400">
        当前筛选条件下暂无匹配作品
      </div>

      <RouterLink
        v-for="item in items"
        :key="item.id"
        :to="`/works/${item.id}`"
        class="flex items-center justify-between gap-4 p-4 hover:bg-zinc-50/80 transition-colors"
      >
        <div class="flex items-center gap-3.5 min-w-0">
          <CoverImage :work-id="item.id" :alt="item.title" size-class="w-12 h-16" />
          <div class="min-w-0 space-y-1">
            <div class="flex items-center gap-2 text-xs text-zinc-500 flex-wrap">
              <span class="font-medium text-zinc-700">{{ item.author_name_snapshot || '未知作者' }}</span>
              <PlatformBadge :platform="item.platform" />
              <span class="text-zinc-400">{{ item.content_type }}</span>
              <span v-if="item.is_demo" class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-500 text-[11px]">
                [演示]
              </span>
              <span v-if="item.life" class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-600 text-[11px]">
                {{ item.life }}
              </span>
            </div>
            <div class="text-sm font-medium text-zinc-900 truncate">{{ item.title || '无标题作品' }}</div>
            <div class="flex items-center gap-4 text-xs text-zinc-400 flex-wrap">
              <span class="inline-flex items-center gap-1">
                <Heart class="w-3 h-3" /> {{ formatCompactCount(item.likes) }}
              </span>
              <span class="inline-flex items-center gap-1">
                <MessageCircle class="w-3 h-3" /> {{ formatCompactCount(item.comments) }}
              </span>
              <span v-if="item.platform === 'youtube'">播放 {{ formatCompactCount(item.views) }}</span>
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

        <div class="flex items-center gap-2.5 shrink-0">
          <GradeBadge :grade="item.grade" />
          <div class="text-right">
            <div
              class="text-xs font-mono font-semibold"
              :class="
                item.grade === 'T3'
                  ? 'text-red-600'
                  : item.grade === 'T2'
                    ? 'text-orange-600'
                    : item.grade === 'T1'
                      ? 'text-amber-700'
                      : 'text-zinc-600'
              "
            >
              R×{{ item.r_value.toFixed(1) }}
            </div>
            <div class="text-[11px] font-mono text-zinc-400">M {{ item.m_value.toFixed(2) }}</div>
          </div>
        </div>
      </RouterLink>
    </div>

    <!-- Pagination -->
    <div v-if="total > pageSize" class="flex items-center justify-between text-xs text-zinc-500">
      <span>第 {{ page }} 页 / 共 {{ Math.ceil(total / pageSize) }} 页</span>
      <div class="flex items-center gap-2">
        <button
          type="button"
          class="px-3 py-1 rounded border border-zinc-200 bg-white disabled:opacity-40"
          :disabled="page <= 1"
          @click="changePage(-1)"
        >
          上一页
        </button>
        <button
          type="button"
          class="px-3 py-1 rounded border border-zinc-200 bg-white disabled:opacity-40"
          :disabled="page * pageSize >= total"
          @click="changePage(1)"
        >
          下一页
        </button>
      </div>
    </div>
  </div>
</template>
