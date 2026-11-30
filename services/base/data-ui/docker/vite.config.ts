import { defineConfig, type Plugin, type Connect } from 'vite'
import vue from '@vitejs/plugin-vue'
import vuetify from 'vite-plugin-vuetify'
import path from 'node:path'

// Mirror traefik's strip-project-prefix middleware so the dev/preview servers
// (and the e2e suite) serve the app under /project/<short_id>/ like the
// platform does.
function stripProjectPrefix(): Plugin {
  const rewrite: Connect.NextHandleFunction = (req, _res, next) => {
    req.url = req.url!.replace(/^\/project\/[^/]+\//, '/')
    next()
  }
  return {
    name: 'strip-project-prefix',
    configureServer(server) {
      server.middlewares.use(rewrite)
    },
    configurePreviewServer(server) {
      server.middlewares.use(rewrite)
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  base: process.env.BASE_URL || '/data-ui/',
  plugins: [vue(), vuetify({ autoImport: true }), stripProjectPrefix()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, 'src'),
    },
  },
  server: {
    host: '0.0.0.0',
    port: 5173,
    // WebSocket upgrades bypass stripProjectPrefix, so the keys accept the prefix themselves.
    proxy: {
      '^(/project/[^/]+)?/data-api': {
        target: 'http://localhost:8080',
        changeOrigin: true,
        ws: true,
        rewrite: path => path.replace(/^(\/project\/[^/]+)?\/data-api/, '')
      },
      '^(/project/[^/]+)?/storage-api': {
        target: 'http://localhost:8081',
        changeOrigin: true,
        rewrite: path => path.replace(/^(\/project\/[^/]+)?\/storage-api/, '')
      },
    },
  },
})
