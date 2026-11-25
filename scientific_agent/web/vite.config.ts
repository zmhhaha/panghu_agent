import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  test: { environment: 'jsdom', setupFiles: './src/test/setup.ts', restoreMocks: true },
  build: { outDir: 'dist' },
  server: {
    proxy: {
      '/api/v1/': {
        target: 'http://127.0.0.1:7860',
        changeOrigin: false,
        rewrite: path => path.replace(/^\/api\/v1\//, '/api/v1/research/')
      }
    }
  }
});
