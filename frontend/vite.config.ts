import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'

// Security Note: envPrefix is restricted to 'VITE_PUBLIC_' so server secrets (TIKHUB_API_KEY,
// DEEPSEEK_API_KEY, WORKER_API_TOKEN, etc.) are NEVER bundled into static frontend assets.
export default defineConfig({
  envPrefix: 'VITE_PUBLIC_',
  plugins: [vue(), tailwindcss()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      '/docs': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
  },
})
