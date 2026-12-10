<script setup lang="ts">
import { Loader2 } from 'lucide-vue-next'

defineProps<{
  open: boolean
  title: string
  confirmLabel?: string
  loading?: boolean
}>()

defineEmits<{
  (e: 'cancel'): void
  (e: 'confirm'): void
}>()
</script>

<template>
  <div
    v-if="open"
    class="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/40 backdrop-blur-[1px] p-4"
  >
    <div class="bg-white rounded-2xl border border-zinc-200 shadow-xl max-w-md w-full p-6 space-y-4">
      <h3 class="text-base font-semibold text-zinc-900">{{ title }}</h3>
      <div class="text-sm text-zinc-600 space-y-2">
        <slot />
      </div>
      <div class="flex items-center justify-end gap-2.5 pt-2">
        <button
          type="button"
          class="px-3.5 py-1.5 rounded-lg text-sm border border-zinc-300 text-zinc-700 hover:bg-zinc-50"
          :disabled="loading"
          @click="$emit('cancel')"
        >
          取消
        </button>
        <button
          type="button"
          class="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-sm bg-zinc-900 text-white hover:bg-zinc-800 disabled:opacity-50"
          :disabled="loading"
          @click="$emit('confirm')"
        >
          <Loader2 v-if="loading" class="w-3.5 h-3.5 animate-spin" />
          <span>{{ loading ? '处理中...' : confirmLabel || '确认执行' }}</span>
        </button>
      </div>
    </div>
  </div>
</template>
