<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { Loader2, Plus, RefreshCw, Trash2, Upload } from 'lucide-vue-next'
import { apiClient } from '../api/client'
import type { CreatorItem } from '../api/types'
import ConfirmDangerModal from '../components/ConfirmDangerModal.vue'
import EmptyStateCard from '../components/EmptyStateCard.vue'
import PlatformBadge from '../components/PlatformBadge.vue'
import { formatCompactCount, formatRelativeTime, tierLabel } from '../utils/format'

const items = ref<CreatorItem[]>([])
const total = ref(0)
const loading = ref(false)
const platformFilter = ref('')
const includeDemo = ref(true)
const keyword = ref('')
const toast = ref('')

// Create Modal
const showCreateModal = ref(false)
const newCreator = ref({
  platform: 'douyin',
  platform_id: '',
  name: '',
  followers: 0,
  notes: '',
})

// Import Modal
const showImportModal = ref(false)
const importJsonText = ref(
  JSON.stringify(
    [
      { platform: 'douyin', platform_id: 'MS4wLjABAAAA_example', name: '示例账号', followers: 25000 },
    ],
    null,
    2
  )
)

// Two-step Delete Confirmation Modal
const deletePreview = ref<{
  creator_id: number
  creator_name: string
  platform: string
  ordinary_works_to_delete: number
  protected_works_to_preserve: number
} | null>(null)
const deleting = ref(false)
const creatingCreator = ref(false)
const importingCreators = ref(false)
const scanningCreatorId = ref<number | null>(null)
const togglingCreatorId = ref<number | null>(null)
const previewDeletingId = ref<number | null>(null)
let disposed = false

function showMsg(msg: string, durationMs = 4500) {
  toast.value = msg
  setTimeout(() => {
    if (toast.value === msg) toast.value = ''
  }, durationMs)
}

async function loadCreators() {
  loading.value = true
  try {
    const res = await apiClient.listCreators({
      platform: platformFilter.value || undefined,
      include_demo: includeDemo.value,
      q: keyword.value.trim() || undefined,
      page: 1,
      page_size: 100,
    })
    items.value = res.items
    total.value = res.total
  } finally {
    loading.value = false
  }
}

async function handleCreateCreator() {
  if (!newCreator.value.platform_id.trim() || creatingCreator.value) return
  creatingCreator.value = true
  try {
    await apiClient.createCreator({
      platform: newCreator.value.platform,
      platform_id: newCreator.value.platform_id.trim(),
      name: newCreator.value.name.trim(),
      followers: Number(newCreator.value.followers || 0),
      notes: newCreator.value.notes,
    })
    showCreateModal.value = false
    newCreator.value = { platform: 'douyin', platform_id: '', name: '', followers: 0, notes: '' }
    showMsg('对标创作者已添加')
    await loadCreators()
  } catch (err: any) {
    showMsg(err?.status === 409 ? '同一数据域内已存在该平台创作者 ID' : `添加失败: ${err?.message}`)
  } finally {
    creatingCreator.value = false
  }
}

async function handleBatchImport() {
  if (importingCreators.value) return
  importingCreators.value = true
  try {
    const parsed = JSON.parse(importJsonText.value)
    const arr = Array.isArray(parsed) ? parsed : parsed.items
    if (!Array.isArray(arr) || !arr.length) {
      showMsg('请输入非空创作者 JSON 数组')
      return
    }
    const res = await apiClient.importCreators(arr, false)
    showImportModal.value = false
    showMsg(`批量导入完成：新增 ${res.created} 个，更新 ${res.updated} 个`)
    await loadCreators()
  } catch (err: any) {
    showMsg(`JSON 导入失败: ${err?.message}`)
  } finally {
    importingCreators.value = false
  }
}

async function handleToggleActive(c: CreatorItem) {
  if (togglingCreatorId.value === c.id) return
  togglingCreatorId.value = c.id
  try {
    await apiClient.updateCreator(c.id, { is_active: !c.is_active })
    showMsg(`已${!c.is_active ? '启用' : '停用'}对「${c.name || c.platform_id}」的监控`, 2500)
    await loadCreators()
  } catch (err: any) {
    showMsg(`切换状态失败: ${err?.message}`)
  } finally {
    if (togglingCreatorId.value === c.id) togglingCreatorId.value = null
  }
}

async function handleScanCreator(c: CreatorItem) {
  if (scanningCreatorId.value === c.id) return
  scanningCreatorId.value = c.id
  try {
    const trig = await apiClient.triggerScan(`creator:${c.id}`)
    showMsg(`正在扫描「${c.name || c.platform_id}」，通常需要 5~15 秒...`, 15000)
    const scanId = trig.scan_id
    for (let i = 0; i < 45; i += 1) {
      if (disposed) return
      await new Promise((resolve) => setTimeout(resolve, 1000))
      if (disposed) return
      const scans = await apiClient.listScans(15)
      const hit = scans.items.find((s) => Number(s.id) === Number(scanId))
      if (!hit || hit.status === 'pending' || hit.status === 'running') continue
      await loadCreators()
      if (hit.status === 'completed') {
        showMsg(`「${c.name || c.platform_id}」扫描完成：同步 ${hit.works_upserted ?? 0} 条作品，检出 ${hit.booms_found ?? 0} 条爆款`, 6000)
      } else {
        const errs = Array.isArray(hit.error_details) ? hit.error_details : []
        const firstErr = errs[0]?.error || hit.status
        showMsg(`「${c.name || c.platform_id}」扫描失败：${firstErr}`, 10000)
      }
      return
    }
    if (!disposed) {
      await loadCreators()
      showMsg(`「${c.name || c.platform_id}」扫描仍在后台进行，请稍后刷新查看`, 5000)
    }
  } catch (err: any) {
    if (!disposed) showMsg(`触发扫描失败: ${err?.message}`, 8000)
  } finally {
    if (scanningCreatorId.value === c.id) scanningCreatorId.value = null
  }
}

async function openDeletePreview(c: CreatorItem) {
  if (previewDeletingId.value === c.id) return
  previewDeletingId.value = c.id
  try {
    deletePreview.value = await apiClient.getCreatorDeletePreview(c.id)
  } catch (err: any) {
    showMsg(`获取删除预览失败: ${err?.message}`)
  } finally {
    if (previewDeletingId.value === c.id) previewDeletingId.value = null
  }
}

async function confirmDeleteCreator() {
  if (!deletePreview.value) return
  deleting.value = true
  try {
    const res = await apiClient.deleteCreator(deletePreview.value.creator_id)
    showMsg(
      `已删除创作者（清理普通作品 ${res.deleted_ordinary_works} 条，无损保留研究资产作品 ${res.preserved_protected_works} 条）`
    )
    deletePreview.value = null
    await loadCreators()
  } finally {
    deleting.value = false
  }
}

onMounted(loadCreators)
onUnmounted(() => {
  disposed = true
})
</script>

<template>
  <div class="space-y-6">
    <div class="flex items-center justify-between flex-wrap gap-3">
      <div>
        <h1 class="text-xl font-semibold text-zinc-900">创作者管理</h1>
        <p class="text-xs text-zinc-500 mt-0.5">管理抖音、小红书、YouTube 对标账号名单（共 {{ total }} 个）</p>
      </div>

      <div class="flex items-center gap-2.5">
        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg border border-zinc-200 bg-white text-xs text-zinc-700 hover:bg-zinc-50"
          @click="showImportModal = true"
        >
          <Upload class="w-3.5 h-3.5" /> JSON 批量导入
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs font-medium hover:bg-zinc-800"
          @click="showCreateModal = true"
        >
          <Plus class="w-3.5 h-3.5" /> 添加创作者
        </button>
      </div>
    </div>

    <div
      v-if="toast"
      class="fixed bottom-5 right-5 z-50 max-w-md px-4 py-2.5 rounded-xl bg-zinc-900 text-white text-xs shadow-lg border border-zinc-700/60"
    >
      {{ toast }}
    </div>

    <!-- Filters -->
    <div class="bg-white rounded-2xl border border-zinc-200/80 p-4 flex items-center gap-3 flex-wrap">
      <select
        v-model="platformFilter"
        class="px-3 py-1.5 rounded-lg border border-zinc-200 text-xs bg-white text-zinc-700"
        @change="loadCreators"
      >
        <option value="">全部平台</option>
        <option value="douyin">抖音</option>
        <option value="xhs">小红书</option>
        <option value="youtube">YouTube</option>
      </select>

      <input
        v-model="keyword"
        type="text"
        placeholder="搜索名称、平台 ID 或备注..."
        class="flex-1 min-w-[200px] px-3 py-1.5 rounded-lg border border-zinc-200 text-xs"
        @keyup.enter="loadCreators"
      />

      <label class="inline-flex items-center gap-1.5 text-xs text-zinc-600 cursor-pointer">
        <input v-model="includeDemo" type="checkbox" class="rounded border-zinc-300" @change="loadCreators" />
        <span>含演示账号</span>
      </label>

      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs disabled:opacity-50"
        :disabled="loading"
        @click="loadCreators"
      >
        <Loader2 v-if="loading" class="w-3.5 h-3.5 animate-spin" />
        <span>{{ loading ? '查询中...' : '查询' }}</span>
      </button>
    </div>

    <EmptyStateCard
      v-if="!loading && items.length === 0"
      title="暂无对标创作者"
      description="点击右上角「添加创作者」或使用 JSON 批量导入抖音、小红书、YouTube 对标账号。"
    />

    <!-- Creators Table -->
    <div v-else class="bg-white rounded-2xl border border-zinc-200/80 overflow-x-auto">
      <table class="w-full text-left border-collapse">
        <thead>
          <tr class="border-b border-zinc-100 text-xs text-zinc-400">
            <th class="py-3 px-4 font-medium">创作者</th>
            <th class="py-3 px-4 font-medium">平台</th>
            <th class="py-3 px-4 font-medium">粉丝 / 体量层</th>
            <th class="py-3 px-4 font-medium">作品 / 爆款</th>
            <th class="py-3 px-4 font-medium">最近扫描</th>
            <th class="py-3 px-4 font-medium">监控状态</th>
            <th class="py-3 px-4 font-medium text-right">操作</th>
          </tr>
        </thead>
        <tbody class="divide-y divide-zinc-100 text-sm">
          <tr v-for="c in items" :key="c.id" class="hover:bg-zinc-50/70">
            <td class="py-3.5 px-4">
              <div class="flex items-center gap-2">
                <RouterLink :to="`/creators/${c.id}`" class="font-medium text-zinc-900 hover:underline">
                  {{ c.name || c.platform_id }}
                </RouterLink>
                <span v-if="c.is_demo" class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-500 text-[11px]">
                  [演示]
                </span>
              </div>
              <div class="text-xs text-zinc-400 font-mono truncate max-w-[200px]">{{ c.platform_id }}</div>
            </td>
            <td class="py-3.5 px-4">
              <PlatformBadge :platform="c.platform" />
            </td>
            <td class="py-3.5 px-4">
              <div class="font-medium text-zinc-900">{{ formatCompactCount(c.followers) }}</div>
              <div class="text-xs text-zinc-400">{{ tierLabel(c.tier) }}</div>
            </td>
            <td class="py-3.5 px-4 text-xs text-zinc-600">
              {{ c.works_count ?? 0 }} 条 / <strong class="text-zinc-900">{{ c.booms_count ?? 0 }}</strong> 爆款
            </td>
            <td class="py-3.5 px-4 text-xs text-zinc-500">
              {{ formatRelativeTime(c.last_scanned_at) }}
            </td>
            <td class="py-3.5 px-4">
              <button
                type="button"
                class="inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs border transition-colors disabled:opacity-50"
                :class="
                  c.is_active
                    ? 'bg-zinc-900 text-white border-zinc-900'
                    : 'bg-zinc-100 text-zinc-500 border-zinc-200'
                "
                :disabled="togglingCreatorId === c.id"
                @click="handleToggleActive(c)"
              >
                <Loader2 v-if="togglingCreatorId === c.id" class="w-3 h-3 animate-spin" />
                <span>{{ togglingCreatorId === c.id ? '切换中' : c.is_active ? '监控中' : '已停用' }}</span>
              </button>
            </td>
            <td class="py-3.5 px-4 text-right">
              <div class="inline-flex items-center gap-2">
                <button
                  type="button"
                  class="inline-flex items-center gap-1 p-1.5 rounded-lg text-xs transition-colors disabled:opacity-60"
                  :class="
                    scanningCreatorId === c.id
                      ? 'px-2.5 bg-zinc-900 text-white'
                      : 'text-zinc-500 hover:text-zinc-900 hover:bg-zinc-100'
                  "
                  title="立即扫描该账号"
                  :disabled="scanningCreatorId === c.id"
                  @click="handleScanCreator(c)"
                >
                  <RefreshCw class="w-3.5 h-3.5" :class="scanningCreatorId === c.id ? 'animate-spin' : ''" />
                  <span v-if="scanningCreatorId === c.id">扫描中</span>
                </button>
                <button
                  type="button"
                  class="p-1.5 rounded-lg text-zinc-500 hover:text-zinc-900 hover:bg-zinc-100 disabled:opacity-50"
                  title="安全删除创作者"
                  :disabled="previewDeletingId === c.id"
                  @click="openDeletePreview(c)"
                >
                  <Loader2 v-if="previewDeletingId === c.id" class="w-3.5 h-3.5 animate-spin" />
                  <Trash2 v-else class="w-3.5 h-3.5" />
                </button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <!-- Add Creator Modal -->
    <div
      v-if="showCreateModal"
      class="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/40 p-4"
    >
      <div class="bg-white rounded-2xl border border-zinc-200 max-w-md w-full p-6 space-y-4">
        <h3 class="text-base font-semibold text-zinc-900">添加对标创作者</h3>
        <div class="space-y-3 text-xs">
          <div>
            <label class="block text-zinc-500 mb-1">平台</label>
            <select v-model="newCreator.platform" class="w-full px-3 py-2 rounded-lg border border-zinc-200">
              <option value="douyin">抖音 (抖音号 / sec_uid / 分享链接)</option>
              <option value="xhs">小红书 (user_id)</option>
              <option value="youtube">YouTube (channel_id)</option>
            </select>
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">平台创作者 ID *</label>
            <input
              v-model="newCreator.platform_id"
              type="text"
              placeholder="抖音填抖音号/sec_uid/链接；小红书填 user_id；YouTube 填 UC..."
              class="w-full px-3 py-2 rounded-lg border border-zinc-200"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">显示名称</label>
            <input
              v-model="newCreator.name"
              type="text"
              placeholder="可选，首次扫描自动补全"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">初始粉丝数（未知填 0）</label>
            <input
              v-model.number="newCreator.followers"
              type="number"
              min="0"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200"
            />
          </div>
        </div>
        <div class="flex justify-end gap-2 pt-2">
          <button
            type="button"
            class="px-3.5 py-1.5 rounded-lg border border-zinc-300 text-xs"
            @click="showCreateModal = false"
          >
            取消
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs disabled:opacity-50"
            :disabled="creatingCreator"
            @click="handleCreateCreator"
          >
            <Loader2 v-if="creatingCreator" class="w-3.5 h-3.5 animate-spin" />
            <span>{{ creatingCreator ? '添加中...' : '确认添加' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Batch Import Modal -->
    <div
      v-if="showImportModal"
      class="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/40 p-4"
    >
      <div class="bg-white rounded-2xl border border-zinc-200 max-w-lg w-full p-6 space-y-4">
        <h3 class="text-base font-semibold text-zinc-900">浏览器 JSON 批量导入创作者</h3>
        <p class="text-xs text-zinc-500">走同源管理接口 `/api/v1/creators/import`，无需机器 Bearer Token。</p>
        <textarea
          v-model="importJsonText"
          rows="8"
          class="w-full rounded-xl border border-zinc-200 p-3 font-mono text-xs"
        />
        <div class="flex justify-end gap-2">
          <button
            type="button"
            class="px-3.5 py-1.5 rounded-lg border border-zinc-300 text-xs"
            @click="showImportModal = false"
          >
            取消
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs disabled:opacity-50"
            :disabled="importingCreators"
            @click="handleBatchImport"
          >
            <Loader2 v-if="importingCreators" class="w-3.5 h-3.5 animate-spin" />
            <span>{{ importingCreators ? '导入中...' : '执行导入' }}</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Two-step Safe Delete Modal -->
    <ConfirmDangerModal
      :open="!!deletePreview"
      title="确认删除对标创作者？"
      confirm-label="确认安全删除"
      :loading="deleting"
      @cancel="deletePreview = null"
      @confirm="confirmDeleteCreator"
    >
      <template v-if="deletePreview">
        <p>
          即将移除创作者 <strong class="text-zinc-900">{{ deletePreview.creator_name }}</strong>：
        </p>
        <ul class="list-disc list-inside space-y-1 text-xs">
          <li>将清理无研究沉淀的普通作品：<strong>{{ deletePreview.ordinary_works_to_delete }}</strong> 条</li>
          <li>
            将自动剥离并<strong class="text-zinc-900">无损保留</strong>的研究资产作品（含人工逐字稿 / L2 拆解 / SOP 引用）：
            <strong>{{ deletePreview.protected_works_to_preserve }}</strong> 条
          </li>
          <li>已沉淀的 SOP 模式库记录：<strong>0</strong> 条被删（100% 完整保留）</li>
        </ul>
      </template>
    </ConfirmDangerModal>
  </div>
</template>
