<script setup lang="ts">
import { computed } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import {
  BookOpen,
  ChevronsLeft,
  ChevronsRight,
  Code2,
  Flame,
  Home,
  Radar,
  Settings,
  Users,
} from 'lucide-vue-next'

defineProps<{
  collapsed: boolean
}>()

defineEmits<{
  (e: 'toggle'): void
}>()

const route = useRoute()

const navItems = [
  { to: '/', label: '仪表盘', icon: Home, matchPrefix: '/' },
  { to: '/creators', label: '创作者', icon: Users, matchPrefix: '/creators' },
  { to: '/boom', label: '爆款', icon: Flame, matchPrefix: '/boom' },
  { to: '/sop', label: 'SOP', icon: BookOpen, matchPrefix: '/sop' },
  { to: '/settings', label: '设置', icon: Settings, matchPrefix: '/settings' },
  { to: '/api-docs', label: 'API', icon: Code2, matchPrefix: '/api-docs' },
]

const activePath = computed(() => route.path)

function isActive(item: (typeof navItems)[number]): boolean {
  if (item.to === '/') {
    return activePath.value === '/'
  }
  if (item.to === '/boom' && activePath.value.startsWith('/works/')) {
    return true
  }
  return activePath.value.startsWith(item.matchPrefix)
}
</script>

<template>
  <aside
    class="bg-zinc-900 text-zinc-300 flex flex-col justify-between shrink-0 transition-all duration-200 select-none"
    :class="collapsed ? 'w-16' : 'w-52'"
  >
    <div>
      <div class="h-14 px-4 flex items-center gap-2.5 border-b border-zinc-800/80">
        <Radar class="w-5 h-5 text-zinc-100 shrink-0" />
        <span v-if="!collapsed" class="text-sm font-semibold text-zinc-100 tracking-wide">爆款监控</span>
      </div>

      <nav class="p-2.5 space-y-1">
        <RouterLink
          v-for="item in navItems"
          :key="item.to"
          :to="item.to"
          class="flex items-center gap-3 px-3 py-2.5 rounded-lg text-sm transition-colors"
          :class="
            isActive(item)
              ? 'bg-zinc-800 text-white font-medium'
              : 'text-zinc-400 hover:text-zinc-100 hover:bg-zinc-800/50'
          "
        >
          <component :is="item.icon" class="w-4 h-4 shrink-0" />
          <span v-if="!collapsed">{{ item.label }}</span>
        </RouterLink>
      </nav>
    </div>

    <button
      type="button"
      class="h-11 px-4 flex items-center justify-center border-t border-zinc-800/80 text-zinc-500 hover:text-zinc-200 transition-colors"
      :title="collapsed ? '展开侧栏' : '收起侧栏'"
      @click="$emit('toggle')"
    >
      <ChevronsRight v-if="collapsed" class="w-4 h-4" />
      <ChevronsLeft v-else class="w-4 h-4" />
    </button>
  </aside>
</template>
