import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

export default defineConfig({
  base: '/ui/',
  plugins: [react()],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:9876',
        changeOrigin: false,
      },
      '/readyz': {
        target: 'http://127.0.0.1:9876',
        changeOrigin: false,
      },
      '/healthz': {
        target: 'http://127.0.0.1:9876',
        changeOrigin: false,
      },
    },
  },
  test: {
    environment: 'happy-dom',
    globals: true,
    setupFiles: './tests/setup.ts',
    css: false,
  },
});
