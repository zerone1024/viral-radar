<script setup lang="ts">
import { ref } from 'vue'
import { RouterView } from 'vue-router'
import AppSidebar from './components/AppSidebar.vue'

const collapsed = ref(false)
</script>

<template>
  <div class="min-h-screen flex bg-zinc-50 text-zinc-900">
    <AppSidebar :collapsed="collapsed" @toggle="collapsed = !collapsed" />
    <main class="flex-1 min-w-0 px-6 py-7 lg:px-10">
      <div class="max-w-6xl mx-auto">
        <RouterView />
      </div>
    </main>
  </div>
</template>
