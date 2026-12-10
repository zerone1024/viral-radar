<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Loader2 } from 'lucide-vue-next'
import { apiClient } from '../api/client'
import type { SettingsViewResponse } from '../api/types'
import ConfirmDangerModal from '../components/ConfirmDangerModal.vue'

const view = ref<SettingsViewResponse | null>(null)
const loading = ref(true)
const saving = ref(false)
const confirmingPricing = ref(false)
const toast = ref('')

const clearPreview = ref<{
  demo_creators_to_delete: number
  demo_works_to_delete: number
  protected_demo_works_to_preserve: number
  demo_sops_to_delete: number
} | null>(null)
const clearingDemo = ref(false)
const loadingDemo = ref(false)
const loadingClearPreview = ref(false)

function notify(msg: string) {
  toast.value = msg
  setTimeout(() => {
    if (toast.value === msg) toast.value = ''
  }, 4000)
}

async function loadSettings() {
  loading.value = true
  try {
    view.value = await apiClient.getSettings()
  } finally {
    loading.value = false
  }
}

async function handleSaveSettings() {
  if (!view.value) return
  saving.value = true
  try {
    const cfg = view.value.config
    // [P0-01]: General settings save NEVER sets confirm_active_pricing and NEVER confirms an unconfirmed target!
    view.value = await apiClient.updateSettings({
      scan_schedule: cfg.scan_schedule,
      scoring: cfg.scoring,
      l1: {
        daily_budget_usd: cfg.l1.daily_budget_usd,
        daily_max_count: cfg.l1.daily_max_count,
        base_url: cfg.l1.base_url,
        model: cfg.l1.model,
        pricing_mode: cfg.l1.pricing_mode,
        price_in_per_1m: cfg.l1.price_in_per_1m,
        price_out_per_1m: cfg.l1.price_out_per_1m,
        fixed_call_cost_usd: cfg.l1.fixed_call_cost_usd,
        max_output_tokens: cfg.l1.max_output_tokens,
      },
      l2: cfg.l2,
    })
    notify('系统设置已保存并热更新生效')
  } catch (err: any) {
    notify(`保存失败 (${err?.status || ''}): ${err?.message}`)
  } finally {
    saving.value = false
  }
}

async function handleConfirmL1Pricing() {
  if (!view.value) return
  confirmingPricing.value = true
  try {
    const cfg = view.value.config
    const eff = view.value.effective_l1_target
    view.value = await apiClient.confirmL1Pricing({
      base_url: eff.base_url_overridden_by_env ? eff.base_url : cfg.l1.base_url || eff.base_url,
      model: eff.model_overridden_by_env ? eff.model : cfg.l1.model || eff.model,
      pricing_mode: cfg.l1.pricing_mode,
      price_in_per_1m: cfg.l1.price_in_per_1m,
      price_out_per_1m: cfg.l1.price_out_per_1m,
      fixed_call_cost_usd: cfg.l1.fixed_call_cost_usd,
    })
    notify('已单独确认并绑定当前生效 L1 网关与费率')
  } catch (err: any) {
    notify(`费率确认失败 (${err?.status || ''}): ${err?.message}`)
  } finally {
    confirmingPricing.value = false
  }
}

async function handleLoadDemo() {
  loadingDemo.value = true
  try {
    const res = await apiClient.loadDemoData()
    notify(`演示数据集已幂等加载（创作者 ${res.demo_creators} 个，作品更新 ${res.demo_works_upserted} 条）`)
    await loadSettings()
  } finally {
    loadingDemo.value = false
  }
}

async function openClearDemoModal() {
  if (loadingClearPreview.value) return
  loadingClearPreview.value = true
  try {
    clearPreview.value = await apiClient.getClearDemoPreview()
  } catch (err: any) {
    notify(`读取演示数据统计失败: ${err?.message}`)
  } finally {
    loadingClearPreview.value = false
  }
}

async function confirmClearDemo() {
  clearingDemo.value = true
  try {
    const res = await apiClient.clearDemoData()
    clearPreview.value = null
    notify(
      `已清理演示数据：移除创作者 ${res.deleted_demo_creators} 个、作品 ${res.deleted_demo_works} 条（保留受保护研究作品 ${res.preserved_protected_works} 条）`
    )
    await loadSettings()
  } finally {
    clearingDemo.value = false
  }
}

/** P1 Live Threshold Quick Preview Table */
const tierThresholdTable = computed(() => {
  if (!view.value) return []
  const t = view.value.config.scoring.tiers
  const l = view.value.config.scoring.grade_ladder
  const rows = [
    { tier: 'S 头部', range: `≥ ${t.s_min_followers.toLocaleString()}`, mBase: t.s_m_base },
    { tier: 'A 中部', range: `≥ ${t.a_min_followers.toLocaleString()}`, mBase: t.a_m_base },
    { tier: 'B 腰部', range: `≥ ${t.b_min_followers.toLocaleString()}`, mBase: t.b_m_base },
    { tier: 'C 素人', range: `< ${t.b_min_followers.toLocaleString()}`, mBase: t.c_m_base },
  ]
  return rows.map((r) => ({
    ...r,
    t1M: (r.mBase * l.t1_m_mult * 100).toFixed(1) + '%',
    t2M: (r.mBase * l.t2_m_mult * 100).toFixed(1) + '%',
    t3M: (r.mBase * l.t3_m_mult * 100).toFixed(1) + '%',
  }))
})

onMounted(loadSettings)
</script>

<template>
  <div class="space-y-6">
    <div class="flex items-center justify-between flex-wrap gap-3">
      <div>
        <h1 class="text-xl font-semibold text-zinc-900">系统设置</h1>
        <p class="text-xs text-zinc-500 mt-0.5">管理错峰扫描计划、三信号评分门槛、L1 硬预算熔断与演示数据</p>
      </div>

      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg bg-zinc-900 text-white text-xs font-medium hover:bg-zinc-800 disabled:opacity-50"
        :disabled="saving || !view"
        @click="handleSaveSettings"
      >
        <Loader2 v-if="saving" class="w-3.5 h-3.5 animate-spin" />
        <span>{{ saving ? '保存中...' : '保存全部设置' }}</span>
      </button>
    </div>

    <div
      v-if="toast"
      class="fixed bottom-5 right-5 z-50 max-w-md px-4 py-2.5 rounded-xl bg-zinc-900 text-white text-xs shadow-lg border border-zinc-700/60"
    >
      {{ toast }}
    </div>

    <template v-if="view">
      <!-- [P0-12] Corrupted Ledger Circuit-Breaker Banner -->
      <div
        v-if="view.l1_today_ledger.ledger_corrupted"
        class="p-4 rounded-2xl bg-red-50 border border-red-200 text-xs text-red-900 space-y-1"
      >
        <div class="font-semibold">今日 L1 财务账本校验异常（已自动熔断暂停付费调用）</div>
        <p>
          检测到今日（{{ view.l1_today_ledger.date }}）账本记录结构或金额字段损坏（{{
            view.l1_today_ledger.ledger_corruption_reason || 'unknown'
          }}）。系统已保留原始账本现场并阻断当日一切新付费 L1 派发，绝不退回零余额。
        </p>
      </div>

      <!-- [P0-3] Restore Hold Security Banner -->
      <div
        v-if="view.l1_today_ledger.reconciliation_hold"
        class="p-4 rounded-2xl bg-amber-50 border border-amber-200 text-xs text-amber-900 space-y-1"
      >
        <div class="font-semibold">历史备份恢复保护已生效（reconciliation_hold）</div>
        <p>
          检测到数据库从历史备份恢复：为防止快照外已发生扣费与条数导致当日超支，今日（{{
            view.l1_today_ledger.date
          }}，Asia/Shanghai）付费 L1 调用已自动冻结，将于次日 00:00 自动恢复正常消费。
        </p>
      </div>

      <!-- 1. Staggered Scan Schedule -->
      <section class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-4">
        <div class="flex items-center justify-between">
          <h2 class="text-sm font-semibold text-zinc-900">1. 每日错峰自动扫描计划（Asia/Shanghai）</h2>
          <label class="inline-flex items-center gap-1.5 text-xs text-zinc-600">
            <input v-model="view.config.scan_schedule.enabled" type="checkbox" class="rounded border-zinc-300" />
            <span>启用定时调度</span>
          </label>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-3 gap-4 text-xs">
          <div>
            <label class="block text-zinc-500 mb-1">抖音扫描时间 (HH:MM)</label>
            <input
              v-model="view.config.scan_schedule.douyin"
              type="text"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 font-mono"
            />
            <div class="mt-1 text-[11px] text-zinc-400">下次触发：{{ view.next_scheduled_runs.douyin || '未启用' }}</div>
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">小红书扫描时间 (HH:MM)</label>
            <input
              v-model="view.config.scan_schedule.xhs"
              type="text"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 font-mono"
            />
            <div class="mt-1 text-[11px] text-zinc-400">下次触发：{{ view.next_scheduled_runs.xhs || '未启用' }}</div>
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">YouTube 扫描时间 (HH:MM)</label>
            <input
              v-model="view.config.scan_schedule.youtube"
              type="text"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 font-mono"
            />
            <div class="mt-1 text-[11px] text-zinc-400">下次触发：{{ view.next_scheduled_runs.youtube || '未启用' }}</div>
          </div>
        </div>
      </section>

      <!-- 2. Scoring Parameters & Live Threshold Lookup Table -->
      <section class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-5">
        <div class="space-y-0.5">
          <h2 class="text-sm font-semibold text-zinc-900">2. 三信号评分参数与证据冻结口径</h2>
          <p class="text-xs text-zinc-400">
            注：修改 YouTube 核心指标口径、基线窗口与体量层 M_base 仅对尚未冻结（is_frozen=0）的新作品生效，绝不篡改已冻结作品的历史基线。
          </p>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-4 text-xs">
          <div>
            <label class="block text-zinc-500 mb-1">YouTube 核心指标口径（仅对未冻结新作生效）</label>
            <select
              v-model="view.config.scoring.youtube_core_metric"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 bg-white"
            >
              <option value="views">播放量 (views) · 默认推荐</option>
              <option value="likes">点赞数 (likes)</option>
            </select>
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">滚动中位数窗口条数 (window)</label>
            <input
              v-model.number="view.config.scoring.baseline_window"
              type="number"
              min="1"
              max="200"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200"
            />
          </div>
        </div>

        <div class="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
          <div>
            <label class="block text-zinc-500 mb-1">S 层 M_base</label>
            <input
              v-model.number="view.config.scoring.tiers.s_m_base"
              type="number"
              step="0.01"
              class="w-full px-3 py-1.5 rounded-lg border border-zinc-200 font-mono"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">A 层 M_base</label>
            <input
              v-model.number="view.config.scoring.tiers.a_m_base"
              type="number"
              step="0.01"
              class="w-full px-3 py-1.5 rounded-lg border border-zinc-200 font-mono"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">B 层 M_base</label>
            <input
              v-model.number="view.config.scoring.tiers.b_m_base"
              type="number"
              step="0.01"
              class="w-full px-3 py-1.5 rounded-lg border border-zinc-200 font-mono"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">C 层 M_base</label>
            <input
              v-model.number="view.config.scoring.tiers.c_m_base"
              type="number"
              step="0.01"
              class="w-full px-3 py-1.5 rounded-lg border border-zinc-200 font-mono"
            />
          </div>
        </div>

        <!-- P1 Live Threshold Preview Table -->
        <div class="rounded-xl bg-zinc-50 border border-zinc-200/70 p-4 space-y-2">
          <div class="text-xs font-medium text-zinc-500">各体量层实际破圈门槛速查预览</div>
          <table class="w-full text-xs text-left">
            <thead>
              <tr class="text-zinc-400 border-b border-zinc-200/70">
                <th class="pb-1.5">体量层</th>
                <th class="pb-1.5">粉丝区间</th>
                <th class="pb-1.5">T1 小爆 (R≥{{ view.config.scoring.grade_ladder.t1_r }})</th>
                <th class="pb-1.5">T2 爆款 (R≥{{ view.config.scoring.grade_ladder.t2_r }})</th>
                <th class="pb-1.5">T3 现象级 (R≥{{ view.config.scoring.grade_ladder.t3_r }})</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-zinc-200/50 text-zinc-700 font-mono">
              <tr v-for="row in tierThresholdTable" :key="row.tier">
                <td class="py-1.5 font-sans font-medium">{{ row.tier }}</td>
                <td class="py-1.5">{{ row.range }}</td>
                <td class="py-1.5">M ≥ {{ row.t1M }}</td>
                <td class="py-1.5">M ≥ {{ row.t2M }}</td>
                <td class="py-1.5">M ≥ {{ row.t3M }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- 3. L1 Hard Budget & L2 Worker Quota -->
      <section class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-5">
        <div class="flex items-center justify-between flex-wrap gap-2">
          <h2 class="text-sm font-semibold text-zinc-900">3. L1 每日美元硬上限与 L2 深度拆解配额</h2>
          <span class="text-xs font-mono text-zinc-600 bg-zinc-100 px-2.5 py-1 rounded-lg">
            今日已占用 ${{ Number(view.l1_today_ledger.total_committed_usd).toFixed(4) }} / ${{
              view.l1_today_ledger.daily_budget_usd
            }}
            · 已完成 {{ view.l1_today_ledger.completed_count }} / {{ view.l1_today_ledger.daily_max_count }} 条
          </span>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-4 gap-4 text-xs">
          <div>
            <label class="block text-zinc-500 mb-1">L1 每日美元硬上限 (USD)</label>
            <input
              v-model="view.config.l1.daily_budget_usd"
              type="text"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 font-mono"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">L1 每日最大完成条数</label>
            <input
              v-model.number="view.config.l1.daily_max_count"
              type="number"
              min="1"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">单次最大输出 Token (上限 512)</label>
            <input
              v-model.number="view.config.l1.max_output_tokens"
              type="number"
              min="1"
              max="512"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 font-mono"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">L1 计费模式</label>
            <select
              v-model="view.config.l1.pricing_mode"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 bg-white"
            >
              <option value="token">按百万 Token 单价上界预扣</option>
              <option value="fixed">按单次固定封顶价预扣</option>
            </select>
          </div>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-3 gap-4 text-xs">
          <template v-if="view.config.l1.pricing_mode === 'token'">
            <div>
              <label class="block text-zinc-500 mb-1">输入单价 ($ / 1M Tokens)</label>
              <input
                v-model="view.config.l1.price_in_per_1m"
                type="text"
                class="w-full px-3 py-2 rounded-lg border border-zinc-200 font-mono"
              />
            </div>
            <div>
              <label class="block text-zinc-500 mb-1">输出单价 ($ / 1M Tokens)</label>
              <input
                v-model="view.config.l1.price_out_per_1m"
                type="text"
                class="w-full px-3 py-2 rounded-lg border border-zinc-200 font-mono"
              />
            </div>
          </template>
          <div v-else>
            <label class="block text-zinc-500 mb-1">单次固定费用 (USD)</label>
            <input
              v-model="view.config.l1.fixed_call_cost_usd"
              type="text"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 font-mono"
            />
          </div>
        </div>

        <!-- [P0-01] Dedicated Effective Target & Explicit Pricing Confirmation Panel -->
        <div class="rounded-xl bg-zinc-50 border border-zinc-200/80 p-4 flex items-center justify-between flex-wrap gap-4 text-xs">
          <div class="space-y-1">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="font-semibold text-zinc-900">当前生效 L1 网关与费率绑定状态</span>
              <span
                class="px-2 py-0.5 rounded font-medium"
                :class="
                  view.effective_l1_target.pricing_confirmed
                    ? 'bg-zinc-900 text-white'
                    : 'bg-amber-100 text-amber-900 border border-amber-300'
                "
              >
                {{ view.effective_l1_target.pricing_confirmed ? '已确认生效' : '待单独确认（付费 L1 已暂停）' }}
              </span>
            </div>
            <div class="text-zinc-600 font-mono">
              生效端点：{{ view.effective_l1_target.base_url }} · 模型：{{ view.effective_l1_target.model }} ·
              <template v-if="view.config.l1.pricing_mode === 'token'">
                费率：In ${{ view.config.l1.price_in_per_1m || '未填' }}/1M · Out ${{ view.config.l1.price_out_per_1m || '未填' }}/1M
              </template>
              <template v-else>
                固定单次费率：${{ view.config.l1.fixed_call_cost_usd || '未填' }}
              </template>
            </div>
            <p class="text-[11px] text-zinc-400">
              普通「保存全部设置」不会自动确认新环境网关的费率；切换端点、模型或单价后，请核对上方参数并点击右侧按钮单独确认绑定。
            </p>
          </div>

          <button
            type="button"
            data-testid="confirm-l1-pricing-btn"
            class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg border border-zinc-900 bg-white text-zinc-900 font-medium hover:bg-zinc-900 hover:text-white transition-colors disabled:opacity-50"
            :disabled="confirmingPricing"
            @click="handleConfirmL1Pricing"
          >
            <Loader2 v-if="confirmingPricing" class="w-3.5 h-3.5 animate-spin" />
            <span>{{ confirmingPricing ? '确认中...' : '单独确认绑定当前端点与费率' }}</span>
          </button>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-3 gap-4 pt-3 border-t border-zinc-100 text-xs">
          <div>
            <label class="block text-zinc-500 mb-1">L2 自动入队最低等级</label>
            <select
              v-model="view.config.l2.auto_enqueue_min_grade"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200 bg-white"
            >
              <option value="T3">仅 T3 现象级</option>
              <option value="T2">T2 爆款及以上（默认）</option>
              <option value="T1">T1 小爆及以上</option>
            </select>
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">L2 每日最大认领配额</label>
            <input
              v-model.number="view.config.l2.daily_max_count"
              type="number"
              min="1"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200"
            />
          </div>
          <div>
            <label class="block text-zinc-500 mb-1">L2 租约有效期 (分钟)</label>
            <input
              v-model.number="view.config.l2.lease_minutes"
              type="number"
              min="1"
              class="w-full px-3 py-2 rounded-lg border border-zinc-200"
            />
          </div>
        </div>
      </section>

      <!-- 4. Read-Only Channel Modes & Boolean Credential Readiness (Zero Plaintext Secrets!) -->
      <section class="bg-white rounded-2xl border border-zinc-200/80 p-6 space-y-4">
        <div class="space-y-0.5">
          <h2 class="text-sm font-semibold text-zinc-900">4. 通道运行模式与环境变量凭证状态（只读零明文）</h2>
          <p class="text-xs text-zinc-400">所有密钥仅通过服务端环境变量注入，前端与接口响应永不回显密钥明文。</p>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 text-xs">
          <div class="p-3.5 rounded-xl bg-zinc-50 border border-zinc-200/70">
            <div class="text-zinc-400">采集通道 (COLLECTOR_MODE)</div>
            <div class="mt-1 font-medium text-zinc-900">
              {{ view.channels.collector_mode }} → 实际驱动: {{ view.channels.effective_collector_driver }}
            </div>
          </div>
          <div class="p-3.5 rounded-xl bg-zinc-50 border border-zinc-200/70">
            <div class="text-zinc-400">L1 通道 (L1_MODE)</div>
            <div class="mt-1 font-medium text-zinc-900">
              {{ view.channels.l1_mode }} → 实际驱动: {{ view.channels.effective_l1_driver }}
            </div>
          </div>
          <div class="p-3.5 rounded-xl bg-zinc-50 border border-zinc-200/70">
            <div class="text-zinc-400">逐字稿通道 (TRANSCRIPT_MODE)</div>
            <div class="mt-1 font-medium text-zinc-900">{{ view.channels.transcript_mode }}</div>
          </div>
        </div>

        <div class="flex flex-wrap gap-2 text-xs">
          <span
            v-for="(ready, key) in view.credentials_ready"
            :key="key"
            class="px-2.5 py-1 rounded-lg border"
            :class="
              ready
                ? 'bg-zinc-900 text-white border-zinc-900'
                : 'bg-zinc-50 text-zinc-400 border-zinc-200'
            "
          >
            {{ key }}: {{ ready ? '已就绪' : '未配置' }}
          </span>
        </div>
      </section>

      <!-- 5. Demo Dataset Management -->
      <section class="bg-white rounded-2xl border border-zinc-200/80 p-6 flex items-center justify-between flex-wrap gap-4">
        <div class="space-y-1">
          <h2 class="text-sm font-semibold text-zinc-900">5. 演示数据集管理（is_demo 物理隔离域）</h2>
          <p class="text-xs text-zinc-500">
            演示数据严格限制在 is_demo=1 命名空间，绝不混入真实账号评分基线；清理操作不会触碰任何真实生产数据或人工研究资产。
          </p>
        </div>

        <div class="flex items-center gap-2.5">
          <button
            type="button"
            class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg border border-zinc-300 bg-white text-xs text-zinc-800 hover:bg-zinc-50 disabled:opacity-50"
            :disabled="loadingDemo"
            @click="handleLoadDemo"
          >
            <Loader2 v-if="loadingDemo" class="w-3.5 h-3.5 animate-spin" />
            <span>{{ loadingDemo ? '加载中...' : '加载演示数据' }}</span>
          </button>
          <button
            type="button"
            class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-zinc-900 text-white text-xs hover:bg-zinc-800 disabled:opacity-50"
            :disabled="loadingClearPreview"
            @click="openClearDemoModal"
          >
            <Loader2 v-if="loadingClearPreview" class="w-3.5 h-3.5 animate-spin" />
            <span>{{ loadingClearPreview ? '统计中...' : '清理演示数据' }}</span>
          </button>
        </div>
      </section>
    </template>

    <!-- Clear Demo Preview Modal -->
    <ConfirmDangerModal
      :open="!!clearPreview"
      title="确认清理演示数据集？"
      confirm-label="确认清理演示数据"
      :loading="clearingDemo"
      @cancel="clearPreview = null"
      @confirm="confirmClearDemo"
    >
      <template v-if="clearPreview">
        <p>仅清理 <code class="px-1 bg-zinc-100 rounded">is_demo = 1</code> 演示记录，真实数据 100% 不受影响：</p>
        <ul class="list-disc list-inside space-y-1 text-xs">
          <li>将移除演示创作者：<strong>{{ clearPreview.demo_creators_to_delete }}</strong> 个</li>
          <li>将移除纯演示作品：<strong>{{ clearPreview.demo_works_to_delete }}</strong> 条</li>
          <li>将移除纯演示 SOP：<strong>{{ clearPreview.demo_sops_to_delete }}</strong> 条</li>
          <li>
            含人工逐字稿或真实 SOP 引用的受保护作品将<strong class="text-zinc-900">自动保留</strong>：
            <strong>{{ clearPreview.protected_demo_works_to_preserve }}</strong> 条
          </li>
        </ul>
      </template>
    </ConfirmDangerModal>
  </div>
</template>
