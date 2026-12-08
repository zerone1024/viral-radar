<script setup lang="ts">
defineProps<{
  title: string
  description: string
}>()
</script>

<template>
  <div class="bg-white rounded-2xl border border-zinc-200/80 p-10 text-center space-y-3">
    <h3 class="text-base font-medium text-zinc-900">{{ title }}</h3>
    <p class="text-sm text-zinc-500 max-w-md mx-auto">{{ description }}</p>
    <div class="pt-2 flex items-center justify-center gap-3 flex-wrap">
      <slot />
    </div>
  </div>
</template>
