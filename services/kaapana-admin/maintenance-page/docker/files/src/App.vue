<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useTheme } from 'vuetify'
import { KAAPANA_THEME_DARK, KAAPANA_THEME_LIGHT, useAuthStore } from '@kaapana/base-ui'
import { loadCommonData, type CommonData } from '@/api/commonData'
import { sessionExpired } from '@/api/http'
import { kaapanaIcons, maintenanceIcons } from '@/utils/icons'
import NotificationHost from '@/components/NotificationHost.vue'

// base-ui's own AuthService.logout() goes to /kaapana-backend/oidc-logout,
// which this page cannot rely on being reachable — the whole point of this
// page is to still work while kaapana-backend is down or not yet installed.
// oauth2-proxy itself always answers, so sign out through it instead.
const LOGOUT_URL = `/oauth2/sign_out?rd=${encodeURIComponent('/auth/realms/kaapana/protocol/openid-connect/logout')}`
function logout() {
  window.location.href = LOGOUT_URL
}

const auth = useAuthStore()
const theme = useTheme()
const route = useRoute()
const commonData = ref<CommonData>({})
const rail = ref(false)

const darkMode = computed({
  get: () => theme.global.name.value === KAAPANA_THEME_DARK,
  set: (dark: boolean) => {
    theme.global.name.value = dark ? KAAPANA_THEME_DARK : KAAPANA_THEME_LIGHT
    const settings = readSettings()
    localStorage.setItem('settings', JSON.stringify({ ...settings, darkMode: dark }))
  },
})

function readSettings(): Record<string, unknown> {
  try {
    const parsed = JSON.parse(localStorage.getItem('settings') || '{}')
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

function applySettings() {
  theme.global.name.value =
    readSettings().darkMode === true ? KAAPANA_THEME_DARK : KAAPANA_THEME_LIGHT
}

function onStorage(event: StorageEvent) {
  if (event.key === 'settings') applySettings()
}

applySettings()

watch(
  () => route.meta.title,
  (title) => {
    document.title = title ? `${title} · Kaapana Maintenance` : 'Kaapana Maintenance'
  },
  { immediate: true },
)

onMounted(async () => {
  window.addEventListener('storage', onStorage)
  auth.checkAuth().catch(() => {})
  try {
    commonData.value = await loadCommonData()
  } catch {
    commonData.value = {}
  }
})
onBeforeUnmount(() => window.removeEventListener('storage', onStorage))

function reload() {
  window.location.reload()
}
</script>

<template>
  <v-app>
    <v-navigation-drawer permanent :rail="rail" :mobile-breakpoint="0">
      <v-list density="compact" nav aria-label="Sections">
        <v-list-item
          :to="{ name: 'platforms' }"
          :prepend-icon="maintenanceIcons.platform"
          title="Platforms"
        />
        <v-list-item
          :to="{ name: 'extensions' }"
          :prepend-icon="maintenanceIcons.extensions"
          title="Extensions"
        />
      </v-list>

      <template #append>
        <div class="d-flex px-1 pt-1 pb-0" :class="rail ? 'flex-column align-center' : ''">
          <v-btn
            icon
            variant="text"
            size="small"
            :title="rail ? 'Expand Sidebar' : 'Collapse Sidebar'"
            aria-label="Toggle navigation"
            @click="rail = !rail"
          >
            <v-icon :icon="kaapanaIcons.sidebar"></v-icon>
          </v-btn>
        </div>
      </template>
    </v-navigation-drawer>

    <v-app-bar density="compact" flat>
      <v-app-bar-title>
        <span data-testid="app-title">{{ commonData.name ?? 'Kaapana' }}</span>
        <span> · Maintenance</span>
      </v-app-bar-title>
      <v-menu v-if="auth.isAuthenticated" :close-on-content-click="false" location="bottom end">
        <template #activator="{ props }">
          <v-btn
            v-bind="props"
            :icon="kaapanaIcons.account"
            aria-label="Account"
            data-testid="account-menu"
          />
        </template>
        <v-card min-width="240">
          <v-card-text>
            <div class="text-subtitle-1" data-testid="username">{{ auth.user.username }}</div>
            <v-switch
              v-model="darkMode"
              label="Dark mode"
              color="primary"
              hide-details
              density="compact"
              class="mt-2"
            />
          </v-card-text>
          <v-card-actions>
            <v-spacer />
            <v-btn
              :prepend-icon="kaapanaIcons.logout"
              variant="text"
              data-testid="logout"
              @click="logout()"
            >
              Log out
            </v-btn>
          </v-card-actions>
        </v-card>
      </v-menu>
    </v-app-bar>

    <v-main>
      <v-container class="page py-6">
        <v-alert
          v-if="sessionExpired"
          type="warning"
          variant="tonal"
          class="mb-4"
          data-testid="session-expired"
        >
          Your session has expired. Reload the page to sign in again.
          <template #append>
            <v-btn variant="text" :prepend-icon="kaapanaIcons.refresh" @click="reload"
              >Reload</v-btn
            >
          </template>
        </v-alert>
        <router-view />
      </v-container>
    </v-main>

    <v-footer app class="text-caption text-medium-emphasis justify-center" data-testid="footer">
      © DKFZ 2018 – {{ new Date().getFullYear()
      }}<template v-if="commonData.version"> | {{ commonData.version }}</template>
    </v-footer>

    <NotificationHost />
  </v-app>
</template>

<style>
#app {
  font-family: Roboto, sans-serif;
}
.page {
  max-width: 1600px;
}
</style>
