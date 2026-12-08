<script setup lang="ts">
import { computed } from 'vue'
import type { Grade } from '../api/types'
import { gradeLabel } from '../utils/format'

const props = defineProps<{
  grade: Grade | string
}>()

/**
 * Restrained color design (F8):
 * ONLY viral grades get saturated accent colors:
 * - T3 (现象级): Red
 * - T2 (爆款): Orange
 * - T1 (小爆): Amber
 * - low_quality & ordinary: Neutral zinc gray
 */
const badgeClass = computed(() => {
  switch (props.grade) {
    case 'T3':
      return 'bg-red-50 text-red-600 ring-1 ring-inset ring-red-200'
    case 'T2':
      return 'bg-orange-50 text-orange-600 ring-1 ring-inset ring-orange-200'
    case 'T1':
      return 'bg-amber-50 text-amber-700 ring-1 ring-inset ring-amber-200'
    default:
      return 'bg-zinc-100 text-zinc-600 ring-1 ring-inset ring-zinc-200'
  }
})
</script>

<template>
  <span
    class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium whitespace-nowrap"
    :class="badgeClass"
    :data-grade="grade"
  >
    {{ gradeLabel(grade) }}
  </span>
</template>
