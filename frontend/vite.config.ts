import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// The mock API (npm run mock) by default; API_TARGET=http://localhost:8000 for the real server.
const target = process.env.API_TARGET || 'http://127.0.0.1:8790'

export default defineConfig({
  plugins: [react()],
  server: { port: 5173, strictPort: true, proxy: { '/api': { target, changeOrigin: false } } },
  build: { target: 'es2022' },
})
