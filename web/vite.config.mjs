import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// Build the SPA into web/dist, then scripts/commit-build.mjs copies the
// compiled artifacts into the served locations:
//   web/templates/index.html   (shell served by web/render.py)
//   web/static/assets/*        (hashed JS/CSS served by core/service.py)
// Runtime deployment never needs node/npm, only the committed artifacts.
export default defineConfig({
  base: '/static/',
  plugins: [react()],
  build: {
    outDir: 'dist',
    assetsDir: 'assets',
    emptyOutDir: true,
    target: 'es2020',
    cssCodeSplit: false,
    sourcemap: false,
    reportCompressedSize: true,
  },
  server: {
    port: 5173,
    proxy: {
      '/api': { target: 'http://127.0.0.1:8770', changeOrigin: true },
    },
  },
});
