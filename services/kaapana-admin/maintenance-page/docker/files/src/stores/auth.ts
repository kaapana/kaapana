import { defineStore } from 'pinia'
import { http } from '@/api/http'

interface Userinfo {
  preferredUsername: string
  groups?: string[]
  user?: string
}

export interface User {
  username: string
  roles: string[]
  groups: string[]
  id: string
}

export const LOGOUT_URL = `/oauth2/sign_out?rd=${encodeURIComponent('/auth/realms/kaapana/protocol/openid-connect/logout')}`

export const useAuthStore = defineStore('auth', {
  state: () => ({
    isAuthenticated: false,
    user: null as User | null,
  }),
  actions: {
    async checkAuth(): Promise<void> {
      try {
        const { data } = await http.get<Userinfo>('/oauth2/userinfo')
        const groups = data.groups ?? []
        this.user = {
          username: data.preferredUsername,
          roles: groups.filter((g) => g.startsWith('role:')).map((g) => g.slice('role:'.length)),
          groups: groups.filter((g) => !g.startsWith('role:')).map((g) => g.replace(/^\//, '')),
          id: data.user ?? '',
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
