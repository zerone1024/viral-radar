<script setup lang="ts">
import { computed, ref } from 'vue'

const props = defineProps<{
  workId: number
  alt?: string
  sizeClass?: string
}>()

const loadFailed = ref(false)
const coverSrc = computed(() => `/api/v1/media/covers/${props.workId}`)
</script>

<template>
  <div
    class="overflow-hidden rounded-lg bg-zinc-100 border border-zinc-200/70 shrink-0 flex items-center justify-center"
    :class="sizeClass || 'w-12 h-16'"
  >
    <img
      v-if="!loadFailed"
      :src="coverSrc"
      :alt="alt || `作品封面 #${workId}`"
      loading="lazy"
      class="w-full h-full object-cover"
      @error="loadFailed = true"
    />
    <span v-else class="text-[10px] text-zinc-400 select-none">封面</span>
  </div>
</template>
