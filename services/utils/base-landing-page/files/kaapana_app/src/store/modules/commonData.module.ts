import kaapanaApiService from '@/common/kaapanaApi.service'
import CommonDataService from '@/common/commonData.service'
import defaultMenu from '@/static/defaultMenu'

import {
  CHECK_AVAILABLE_WEBSITES,
  LOAD_MENU,
  LOAD_COMMON_DATA,
  GET_POLICY_DATA,
} from '@/store/actions.type'
import { SET_AVAILABLE_WEBISTES, SET_MENU, SET_COMMON_DATA, SET_POLICY_DATA } from '@/store/mutations.type'


const defaults = {
  externalWebpages: {},
  // Configurable main-menu layout; null until defaultMenu.json is loaded from the
  // landing-page-config ConfigMap (the getter falls back to the built-in default)
  menu: null,
  commonData: {},
  policyData: {},
}

const state = Object.assign({}, defaults)

const getters = {
  externalWebpages(state: any) {
    return state.externalWebpages
  },
  commonData(state: any) {
    return state.commonData
  },
  menu(state: any, getters: any, rootState: any, rootGetters: any) {
    // Fall back to the built-in default menu until (or in case) no
    // defaultMenu.json is available from the ConfigMap
    const menu: any = state.menu || defaultMenu
    // Role-specific layouts: an optional "roleMenus" list allows a completely
    // different menu per Keycloak role (e.g. principal-investigator vs scientist).
    // The FIRST entry whose role the user has wins (list order = precedence for
    // users with several roles); users matching no entry get the default "items".
    // This only selects the layout — access itself is still enforced by the OPA
    // policy checks (checkAuthR) applied to every rendered entry.
    const userRoles: string[] = (rootGetters.currentUser && rootGetters.currentUser.roles) || []
    const roleMenu = (menu.roleMenus || []).find((rm: any) => userRoles.includes(rm.role))
    return roleMenu ? { items: roleMenu.items || [] } : menu
  },
  workflowsList(state: any, getters: any) {
    // Previously a hardcoded list; now derived from the configurable (and
    // role-selected) menu so the Home view tiles stay in sync with menu
    // customizations. Uses the group with key "workflows" (or the first group
    // as fallback), in the legacy [label, icon, to] tuple format expected by Home.vue.
    const items: any[] = getters.menu.items || []
    const group = items.find((i: any) => i.type === 'group' && i.key === 'workflows')
      || items.find((i: any) => i.type === 'group')
    // Only internal links (plain string "to"): Home.vue runs checkAuthR on the
    // path and cannot render {section, subSection} iframe references as tiles.
    return group
      ? (group.items || [])
          .filter((i: any) => typeof i.to === 'string')
          .map((i: any) => [i.label, i.icon, i.to])
      : []
  },
  policyData(state: any) {
    return state.policyData
  },
}

const actions = {
  [GET_POLICY_DATA](context: any) {
    return new Promise((resolve: any) => {
      kaapanaApiService.getPolicyData().then((policyData: any) => {
        context.commit(SET_POLICY_DATA, policyData)
        resolve(true)
      }).catch((err: any) => {
        console.log(err)
        resolve(false)
      })
    })
  },
  [CHECK_AVAILABLE_WEBSITES](context: any) {
    return new Promise((resolve: any) => {
      kaapanaApiService.getExternalWebpages().then((externalWebpages: any) => {
        context.commit(SET_AVAILABLE_WEBISTES, externalWebpages)
        resolve(true)
      }).catch((err: any) => {
        console.log(err)
        resolve(false)
      })
    })
  },
  [LOAD_MENU](context: any) {
    return new Promise((resolve: any) => {
      kaapanaApiService.getMenu().then((menu: any) => {
        // null means no defaultMenu.json in the ConfigMap -> keep built-in default
        if (menu) {
          context.commit(SET_MENU, menu)
        }
        resolve(true)
      })
    })
  },
  [LOAD_COMMON_DATA](context: any) {
    return new Promise((resolve: any) => {
      CommonDataService.getCommonData().then((commonData: any) => {
        context.commit(SET_COMMON_DATA, commonData)
        resolve(true)
      }).catch((err: any) => {
        console.log(err)
        resolve(false)
      })
    })
  }
}

const mutations = {
  [SET_AVAILABLE_WEBISTES](state: any, externalWebpages: any) {
    state.externalWebpages = externalWebpages
  },
  [SET_MENU](state: any, menu: any) {
    state.menu = menu
  },
  [SET_COMMON_DATA](state: any, commonData: any) {
    state.commonData = commonData
  },
  [SET_POLICY_DATA](state: any, policyData: any) {
    state.policyData = policyData
  },
}
export default {
  state,
  actions,
  mutations,
  getters,
}
