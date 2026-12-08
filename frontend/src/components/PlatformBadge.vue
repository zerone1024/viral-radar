<script setup lang="ts">
import type { Platform } from '../api/types'
import { platformLabel } from '../utils/format'

defineProps<{
  platform: Platform | string
}>()
</script>

<template>
  <span
    class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs bg-zinc-100 text-zinc-600 border border-zinc-200/80 whitespace-nowrap"
  >
    <span>{{ platformLabel(platform) }}</span>
  </span>
</template>
