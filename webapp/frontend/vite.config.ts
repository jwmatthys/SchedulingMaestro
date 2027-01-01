import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  base: './',
  build: {
    assetsInlineLimit: (filePath) => (
      !filePath.endsWith("maestro-daylight.png") &&
      !filePath.endsWith("maestro-midnight.png") &&
      !filePath.endsWith("maestro-high-contrast.png")
    ),
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
  },
  test: {
    environment: 'jsdom',
    setupFiles: './src/test/setup.ts',
    clearMocks: true,
  },
})
