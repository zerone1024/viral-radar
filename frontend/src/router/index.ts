import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import DashboardView from '../views/DashboardView.vue'
import BoomFeedView from '../views/BoomFeedView.vue'
import WorkDetailView from '../views/WorkDetailView.vue'
import CreatorsView from '../views/CreatorsView.vue'
import CreatorDetailView from '../views/CreatorDetailView.vue'
import SopLibraryView from '../views/SopLibraryView.vue'
import SettingsView from '../views/SettingsView.vue'
import ApiDocsView from '../views/ApiDocsView.vue'

export const routes: RouteRecordRaw[] = [
  { path: '/', name: 'dashboard', component: DashboardView },
  { path: '/boom', name: 'boom', component: BoomFeedView },
  { path: '/works/:id', name: 'work-detail', component: WorkDetailView, props: true },
  { path: '/creators', name: 'creators', component: CreatorsView },
  { path: '/creators/:id', name: 'creator-detail', component: CreatorDetailView, props: true },
  { path: '/sop', name: 'sop', component: SopLibraryView },
  { path: '/settings', name: 'settings', component: SettingsView },
  { path: '/api-docs', name: 'api-docs', component: ApiDocsView },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
})
