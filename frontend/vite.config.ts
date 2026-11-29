import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// 构建产物直接输出到 Python 包内，由 FastAPI 单端口提供（python -m agentgenerator.api → http://127.0.0.1:8800/）
export default defineConfig({
  plugins: [react()],
  base: '/',
  build: {
    outDir: '../src/agentgenerator/web_dist', // 相对 frontend/ 解析
    emptyOutDir: true,
    chunkSizeWarningLimit: 900,
  },
  server: {
    port: 5173,
    proxy: { '/api': 'http://127.0.0.1:8800' },
  },
})
