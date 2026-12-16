import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// 正式构建产物由后端提供；开发期可用 `npm run dev`。
// 不使用在线字体、CDN 或地图瓦片：所有资源均在本地打包。
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: 'dist',
    sourcemap: false,
    chunkSizeWarningLimit: 2500,
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      // 仅开发期把 /api 转发到本地 FastAPI（127.0.0.1:8000）。
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: false,
      },
    },
  },
});
