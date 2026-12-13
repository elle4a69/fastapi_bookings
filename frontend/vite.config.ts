import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { VitePWA } from 'vite-plugin-pwa'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

// https://vite.dev/config/
export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    VitePWA({
      registerType: 'autoUpdate',
      includeAssets: ['favicon.ico', 'favicon.svg', 'apple-touch-icon.png', 'icons/*.png'],
      manifest: {
        name: 'FastAPI Bookings & SMS Assistant',
        short_name: 'Bookings',
        description: 'FastAPI Bookings, Customer Arrivals & SMS Assistant',
        theme_color: '#0f172a',
        background_color: '#ffffff',
        display: 'standalone',
        orientation: 'any',
        scope: '/',
        start_url: '/admin/sms-assistant',
        icons: [
          {
            src: '/icons/pwa-192x192.png',
            sizes: '192x192',
            type: 'image/png',
          },
          {
            src: '/icons/pwa-512x512.png',
            sizes: '512x512',
            type: 'image/png',
          },
          {
            src: '/icons/maskable-icon-512x512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'maskable',
          },
        ],
        shortcuts: [
          {
            name: 'SMS Inbox',
            url: '/admin/sms-assistant',
            icons: [{ src: '/icons/pwa-192x192.png', sizes: '192x192' }],
          },
          {
            name: 'Lobby Arrivals',
            url: '/admin/sms-assistant?tab=arrivals',
            icons: [{ src: '/icons/pwa-192x192.png', sizes: '192x192' }],
          },
        ],
      },
      devOptions: {
        // Keep a development worker registered so browsers with an existing
        // registration receive this corrected configuration. API navigation is
        // still explicitly denied below and continues through Vite's proxy.
        enabled: true,
      },
      workbox: {
        // Import custom Web Push notification handler alongside Workbox runtime.
        importScripts: ['/push-sw.js'],
        // API, short-link redirects, and Mapbox static paths are never SPA navigations.
        // Excluding them keeps /api/*, /s/*, /a/*, /c/*, and /map/* on the network path.
        navigateFallbackDenylist: [/^\/api(?:\/|$)/, /^\/s(?:\/|$)/, /^\/a(?:\/|$)/, /^\/c(?:\/|$)/, /^\/map(?:\/|$)/],
        // Keep Workbox diagnostics out of browser consoles. In particular, a
        // denied API navigation must not emit a misleading "No route found"
        // message while the browser continues to the network.
        disableDevLogs: true,
      },
    }),
  ],
  server: {
    port: 7070,
    strictPort: true,
    host: true,
    allowedHosts: true,
    proxy: {
      '/api': {
        target: process.env.VITE_API_PROXY_TARGET || 'http://localhost:7080',
        changeOrigin: true,
        ws: true,
      },
      '/s': {
        target: process.env.VITE_API_PROXY_TARGET || 'http://localhost:7080',
        changeOrigin: true,
      },
      '/a': {
        target: process.env.VITE_API_PROXY_TARGET || 'http://localhost:7080',
        changeOrigin: true,
      },
      '/c': {
        target: process.env.VITE_API_PROXY_TARGET || 'http://localhost:7080',
        changeOrigin: true,
      },
    },
  },
  resolve: {
    alias: {
      '@': path.resolve(path.dirname(fileURLToPath(import.meta.url)), './src'),
    },
  },
})
