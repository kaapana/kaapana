import { defineStore } from 'pinia'
import { AuthService, type UserinfoJwt } from '@kaapana/base-ui'

export interface User {
  username: string
  roles: string[]
  groups: string[]
  id: string
}

// base-ui's own AuthService.logout() goes to /kaapana-backend/oidc-logout,
// which this page cannot rely on being reachable — the whole point of this
// page is to still work while kaapana-backend is down or not yet installed.
// oauth2-proxy itself always answers, so sign out through it instead.
export const LOGOUT_URL = `/oauth2/sign_out?rd=${encodeURIComponent('/auth/realms/kaapana/protocol/openid-connect/logout')}`

export const useAuthStore = defineStore('auth', {
  state: () => ({
    isAuthenticated: false,
    user: null as User | null,
  }),
  actions: {
    // Reuses base-ui's AuthService for the actual /oauth2/userinfo call and
    // JWT shape — only the store's own null-when-signed-out shape and logout
    // target are kept local.
    async checkAuth(): Promise<void> {
      try {
        const jwt: UserinfoJwt = await AuthService.getToken()
        const groups = jwt.groups ?? []
        this.user = {
          username: jwt.preferredUsername,
          roles: groups.filter((g) => g.startsWith('role:')).map((g) => g.slice('role:'.length)),
          groups: groups.filter((g) => !g.startsWith('role:')).map((g) => g.replace(/^\//, '')),
          id: jwt.user,
        }
        this.isAuthenticated = true
      } catch {
        this.user = null
        this.isAuthenticated = false
      }
    },
    logout() {
      this.isAuthenticated = false
      this.user = null
      window.location.href = LOGOUT_URL
    },
  },
})
