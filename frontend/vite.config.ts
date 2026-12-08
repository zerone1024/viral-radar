import { defineConfig, type UserConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'
import { createDevProxyRules } from './src/utils/devProxyRules'

const backendProxyTarget =
  (globalThis as any).process?.env?.VITE_BACKEND_PROXY_TARGET || 'http://127.0.0.1:8000'

// Security Note: envPrefix is restricted to 'VITE_PUBLIC_' so server secrets (TIKHUB_API_KEY,
// DEEPSEEK_API_KEY, WORKER_API_TOKEN, etc.) are NEVER bundled into static frontend assets.
export default defineConfig({
  envPrefix: 'VITE_PUBLIC_',
  plugins: [vue(), tailwindcss()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: createDevProxyRules(backendProxyTarget),
  },
  test: {
    environment: 'jsdom',
    globals: true,
  },
} as UserConfig)
