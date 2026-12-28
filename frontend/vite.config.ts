import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const API_TARGET = process.env.VITE_API_TARGET || 'http://127.0.0.1:8000'
const UI_PORT = Number(process.env.VITE_PORT || 5173)

export default defineConfig({
  plugins: [react()],
  server: {
    port: UI_PORT,
    proxy: {
      '/v1': API_TARGET,
      '/api': API_TARGET,
      '/health': API_TARGET,
    },
  },
})
