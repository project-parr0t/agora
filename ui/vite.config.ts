import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { viteSingleFile } from 'vite-plugin-singlefile';
import fs from 'node:fs';
import path from 'node:path';

export default defineConfig({
  plugins: [
    react(),
    viteSingleFile(),
    {
      name: 'rename-to-app-html',
      closeBundle() {
        const src = path.resolve(__dirname, 'dist/index.html');
        const dst = path.resolve(__dirname, 'dist/app.html');
        if (fs.existsSync(src)) {
          fs.renameSync(src, dst);
        }
      },
    },
  ],
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    assetsInlineLimit: 100000000,
    target: 'es2022',
  },
});
