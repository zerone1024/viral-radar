<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { Check, Copy, Edit3, Loader2, Plus, Trash2 } from 'lucide-vue-next'
import { apiClient } from '../api/client'
import type { Platform, SopItem } from '../api/types'
import EmptyStateCard from '../components/EmptyStateCard.vue'
import PlatformBadge from '../components/PlatformBadge.vue'

const items = ref<SopItem[]>([])
const loading = ref(false)
const lifeFilter = ref('')
const platformFilter = ref('')
const keyword = ref('')
const includeDemo = ref(true)
const toast = ref('')

const showEditor = ref(false)
const editingId = ref<number | null>(null)
const savingSop = ref(false)
const deletingSopId = ref<number | null>(null)
const copiedSopId = ref<number | null>(null)
const form = ref({
  title: '',
  category: '通用',
  platforms: ['douyin'] as Platform[],
  life: '长青' as '长青' | '时效',
  hook_formula: '',
  structure_template: '',
  triggers_text: '',
  checklist_text: '',
  anti_patterns: '',
  notes: '',
})

function notify(msg: string) {
  toast.value = msg
  setTimeout(() => {
    if (toast.value === msg) toast.value = ''
  }, 3000)
}

async function loadSops() {
  loading.value = true
  try {
    const res = await apiClient.listSops({
      life: lifeFilter.value || undefined,
      platform: platformFilter.value || undefined,
      q: keyword.value.trim() || undefined,
      include_demo: includeDemo.value,
      evergreen_first: true,
    })
    items.value = res.items
  } finally {
    loading.value = false
  }
}

function openCreate() {
  editingId.value = null
  form.value = {
    title: '',
    category: '方法论拆解',
    platforms: ['douyin'],
    life: '长青',
    hook_formula: '',
    structure_template: '',
    triggers_text: '认知反差, 清单化框架',
    checklist_text: '前3秒是否砍掉铺垫？\n结尾是否有可执行下一步？',
    anti_patterns: '',
    notes: '',
  }
  showEditor.value = true
}

function openEdit(item: SopItem) {
  editingId.value = item.id
  form.value = {
    title: item.title,
    category: item.category,
    platforms: [...item.platforms],
    life: item.life,
    hook_formula: item.hook_formula,
    structure_template: item.structure_template,
    triggers_text: item.triggers.join(', '),
    checklist_text: item.checklist.join('\n'),
    anti_patterns: item.anti_patterns,
    notes: item.notes,
  }
  showEditor.value = true
}

async function handleSaveSop() {
  if (!form.value.title.trim() || savingSop.value) return
  savingSop.value = true
  try {
    const payload = {
      title: form.value.title.trim(),
      category: form.value.category.trim() || '通用',
      platforms: form.value.platforms,
      life: form.value.life,
      hook_formula: form.value.hook_formula,
      structure_template: form.value.structure_template,
      triggers: form.value.triggers_text
        .split(/[,，]/)
        .map((s) => s.trim())
        .filter(Boolean),
      checklist: form.value.checklist_text
        .split('\n')
        .map((s) => s.trim())
        .filter(Boolean),
      anti_patterns: form.value.anti_patterns,
      notes: form.value.notes,
    }
    if (editingId.value) {
      await apiClient.updateSop(editingId.value, payload)
      notify('SOP 模式已更新（标记为真实研究资产）')
    } else {
      await apiClient.createSop(payload)
      notify('已新建长青/时效 SOP 模式')
    }
    showEditor.value = false
    await loadSops()
  } catch (err: any) {
    notify(`保存失败: ${err?.message}`)
  } finally {
    savingSop.value = false
  }
}

async function handleDeleteSop(item: SopItem) {
  if (deletingSopId.value === item.id) return
  deletingSopId.value = item.id
  try {
    await apiClient.deleteSop(item.id)
    notify('SOP 模式已删除')
    await loadSops()
  } catch (err: any) {
    notify(`删除失败: ${err?.message}`)
  } finally {
    if (deletingSopId.value === item.id) deletingSopId.value = null
  }
}

async function handleCopySopMarkdown(item: SopItem) {
  const md = [
    `# SOP：${item.title} [${item.life}]`,
    `- 分类：${item.category} | 适用平台：${item.platforms.join(', ')}`,
    `\n## 开场钩子公式\n${item.hook_formula}`,
    `\n## 结构模板\n${item.structure_template}`,
    item.checklist.length ? `\n## 执行检查单\n${item.checklist.map((c) => `- [ ] ${c}`).join('\n')}` : '',
    item.anti_patterns ? `\n## 避坑红线\n${item.anti_patterns}` : '',
  ]
    .filter(Boolean)
    .join('\n')
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(md)
  }
  copiedSopId.value = item.id
  setTimeout(() => {
    if (copiedSopId.value === item.id) copiedSopId.value = null
  }, 2000)
  notify('已复制 SOP Markdown 卡片')
}

onMounted(loadSops)
</script>

<template>
  <div class="space-y-6">
    <div class="flex items-center justify-between flex-wrap gap-3">
      <div>
        <h1 class="text-xl font-semibold text-zinc-900">SOP 选题模式库</h1>
        <p class="text-xs text-zinc-500 mt-0.5">默认长青模式优先排序，沉淀可跨周期复用的钩子与叙事结构</p>
      </div>

      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs font-medium hover:bg-zinc-800"
        @click="openCreate"
      >
        <Plus class="w-3.5 h-3.5" /> 新建 SOP 模式
      </button>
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
        v-model="lifeFilter"
        class="px-3 py-1.5 rounded-lg border border-zinc-200 text-xs bg-white"
        @change="loadSops"
      >
        <option value="">全部（长青优先）</option>
        <option value="长青">仅看长青模式</option>
        <option value="时效">仅看时效热点</option>
      </select>

      <select
        v-model="platformFilter"
        class="px-3 py-1.5 rounded-lg border border-zinc-200 text-xs bg-white"
        @change="loadSops"
      >
        <option value="">全部平台</option>
        <option value="douyin">抖音</option>
        <option value="xhs">小红书</option>
        <option value="youtube">YouTube</option>
      </select>

      <input
        v-model="keyword"
        type="text"
        placeholder="搜索钩子公式、结构模板或标题..."
        class="flex-1 min-w-[200px] px-3 py-1.5 rounded-lg border border-zinc-200 text-xs"
        @keyup.enter="loadSops"
      />

      <label class="inline-flex items-center gap-1.5 text-xs text-zinc-600 cursor-pointer">
        <input v-model="includeDemo" type="checkbox" class="rounded border-zinc-300" @change="loadSops" />
        <span>含演示模式</span>
      </label>
    </div>

    <EmptyStateCard
      v-if="!loading && items.length === 0"
      title="SOP 模式库暂无卡片"
      description="从爆款作品详情页一键沉淀 L2 深度拆解，或点击右上角手动新建可复用选题 SOP。"
    />

    <!-- SOP Cards -->
    <div v-else class="grid grid-cols-1 lg:grid-cols-2 gap-5">
      <div
        v-for="item in items"
        :key="item.id"
        class="bg-white rounded-2xl border border-zinc-200/80 p-5 flex flex-col justify-between space-y-4"
      >
        <div class="space-y-3">
          <div class="flex items-start justify-between gap-3">
            <div class="space-y-1">
              <div class="flex items-center gap-2 flex-wrap">
                <span class="px-2 py-0.5 rounded text-xs font-medium bg-zinc-900 text-white">
                  {{ item.life }}
                </span>
                <span class="px-2 py-0.5 rounded text-xs bg-zinc-100 text-zinc-600">{{ item.category }}</span>
                <PlatformBadge v-for="p in item.platforms" :key="p" :platform="p" />
                <span v-if="item.is_demo" class="px-1.5 py-0.5 rounded bg-zinc-100 text-zinc-500 text-[11px]">
                  [演示]
                </span>
              </div>
              <h2 class="text-base font-semibold text-zinc-900 pt-1">{{ item.title }}</h2>
            </div>

            <div class="flex items-center gap-1 shrink-0">
              <button
                type="button"
                class="p-1.5 rounded-lg text-zinc-400 hover:text-zinc-900 hover:bg-zinc-100"
                title="复制 Markdown"
                @click="handleCopySopMarkdown(item)"
              >
                <Check v-if="copiedSopId === item.id" class="w-3.5 h-3.5 text-emerald-600" />
                <Copy v-else class="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                class="p-1.5 rounded-lg text-zinc-400 hover:text-zinc-900 hover:bg-zinc-100"
                title="编辑 SOP"
                @click="openEdit(item)"
              >
                <Edit3 class="w-3.5 h-3.5" />
              </button>
              <button
                type="button"
                class="p-1.5 rounded-lg text-zinc-400 hover:text-zinc-900 hover:bg-zinc-100 disabled:opacity-50"
                title="删除 SOP"
                :disabled="deletingSopId === item.id"
                @click="handleDeleteSop(item)"
              >
                <Loader2 v-if="deletingSopId === item.id" class="w-3.5 h-3.5 animate-spin" />
                <Trash2 v-else class="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          <div v-if="item.hook_formula" class="p-3 rounded-xl bg-zinc-50 border border-zinc-200/60 text-xs space-y-1">
            <div class="text-zinc-400 font-medium">钩子公式</div>
            <div class="text-zinc-800 leading-relaxed">{{ item.hook_formula }}</div>
          </div>

          <div v-if="item.structure_template" class="p-3 rounded-xl bg-zinc-50 border border-zinc-200/60 text-xs space-y-1">
            <div class="text-zinc-400 font-medium">结构模板</div>
            <div class="text-zinc-800 leading-relaxed">{{ item.structure_template }}</div>
          </div>

          <div v-if="item.checklist.length" class="space-y-1 text-xs">
            <div class="text-zinc-400">执行检查单</div>
            <ul class="list-disc list-inside text-zinc-700 space-y-0.5">
              <li v-for="(chk, idx) in item.checklist" :key="idx">{{ chk }}</li>
            </ul>
          </div>
        </div>

        <!-- Source Work Backlink -->
        <div v-if="item.source_works.length" class="pt-3 border-t border-zinc-100 text-xs text-zinc-500">
          <div v-for="sw in item.source_works" :key="sw.work_id" class="flex items-center justify-between gap-2">
            <RouterLink
              v-if="sw.work_available"
              :to="`/works/${sw.work_id}`"
              class="text-zinc-800 hover:underline truncate"
            >
              来源作品：{{ sw.title_snapshot || `#${sw.work_id}` }}（{{ sw.author_snapshot }}）→
            </RouterLink>
            <span v-else class="text-zinc-400 truncate">
              来源作品快照：{{ sw.title_snapshot }}（原作品已移除）
            </span>
          </div>
        </div>
      </div>
    </div>

    <!-- Create / Edit Modal -->
    <div v-if="showEditor" class="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/40 p-4">
      <div class="bg-white rounded-2xl border border-zinc-200 max-w-lg w-full p-6 space-y-4 max-h-[90vh] overflow-y-auto">
        <h3 class="text-base font-semibold text-zinc-900">{{ editingId ? '编辑 SOP 模式' : '新建 SOP 模式' }}</h3>
        <div class="space-y-3 text-xs">
          <div>
            <label class="block text-zinc-500 mb-1">模式标题 *</label>
            <input v-model="form.title" type="text" class="w-full px-3 py-2 rounded-lg border border-zinc-200" />
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="block text-zinc-500 mb-1">生命周期</label>
              <select v-model="form.life" class="w-full px-3 py-2 rounded-lg border border-zinc-200">
                <option value="长青">长青</option>
                <option value="时效">时效</option>
              </select>
            </div>
            <div>
              <label class="block text-zinc-500 mb-1">分类标签</label>
              <input v-model="form.category" type="text" class="w-full px-3 py-2 rounded-lg border border-zinc-200" />
            </div>
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">适用平台</label>
            <div class="flex items-center gap-4">
              <label class="inline-flex items-center gap-1.5">
                <input v-model="form.platforms" type="checkbox" value="douyin" /> 抖音
              </label>
              <label class="inline-flex items-center gap-1.5">
                <input v-model="form.platforms" type="checkbox" value="xhs" /> 小红书
              </label>
              <label class="inline-flex items-center gap-1.5">
                <input v-model="form.platforms" type="checkbox" value="youtube" /> YouTube
              </label>
            </div>
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">钩子公式</label>
            <textarea v-model="form.hook_formula" rows="2" class="w-full px-3 py-2 rounded-lg border border-zinc-200" />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">叙事结构模板</label>
            <textarea v-model="form.structure_template" rows="3" class="w-full px-3 py-2 rounded-lg border border-zinc-200" />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">执行检查单（每行一项）</label>
            <textarea v-model="form.checklist_text" rows="3" class="w-full px-3 py-2 rounded-lg border border-zinc-200" />
          </div>
        </div>
        <div class="flex justify-end gap-2 pt-2">
          <button
            type="button"
            class="px-3.5 py-1.5 rounded-lg border border-zinc-300 text-xs"
            @click="showEditor = false"
          >
            取消
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs disabled:opacity-50"
            :disabled="savingSop"
            @click="handleSaveSop"
          >
            <Loader2 v-if="savingSop" class="w-3.5 h-3.5 animate-spin" />
            <span>{{ savingSop ? '保存中...' : '保存 SOP' }}</span>
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
