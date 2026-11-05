<template>
  <div id="app">
    <v-app id="inspire">
      <notifications position="bottom right" width="20%" :duration="5000" />
      <v-navigation-drawer
          v-model="drawer" app mobile-breakpoint="0"
          :mini-variant.sync="mini"
          permanent
        >
        <div class="blue py-2 mb-5">
          <v-list-item class="px-2 pb-2">
            <router-link to="/" class="d-inline-block">
              <v-list-item-avatar color="white" class="logo-avatar">
                <v-img src="/favicon.ico" title="Kaapana" contain></v-img>
              </v-list-item-avatar>
            </router-link>

            <v-spacer></v-spacer>

            <v-btn icon @click.stop="mini = !mini" title="Collapse Sidebar">
              <v-icon>mdi-dock-left</v-icon>
            </v-btn>
            <About/>
            <v-menu
              v-if="isAuthenticated"
              :close-on-content-click="false"
              bottom left offset-y
            >
              <template v-slot:activator="{ on }">
                <v-btn v-on="on" icon="icon" title="User">
                  <v-icon>mdi-account-circle</v-icon>
                </v-btn>
              </template>
              <v-card>
                <v-list>
                  <v-list-item>
                    <v-list-item-avatar>
                      <v-icon>mdi-account-circle</v-icon>
                    </v-list-item-avatar>
                    <v-list-item-content>
                      <v-list-item-title>{{ currentUser.username }}</v-list-item-title>
                      <v-list-item-subtitle>Welcome back!</v-list-item-subtitle>
                    </v-list-item-content>
                  </v-list-item>
                </v-list>
                <v-card-actions>
                  <v-spacer></v-spacer>
                  <v-btn depressed block @click="logout()">
                    Log Out
                    <v-icon right>mdi-exit-to-app</v-icon>
                  </v-btn>
                </v-card-actions>
              </v-card>
            </v-menu>
          </v-list-item>

          <v-btn
            text block
            class="mb-n2"
            @click.stop="mini = !mini" title="Collapse Sidebar"
            v-if="mini"
          >
            <v-icon>mdi-dock-left</v-icon>
          </v-btn>

          <v-container v-if="!mini">
            <v-row>
            <v-col class="px-2 py-0">
              <Settings></Settings>
            </v-col>
            <v-col class="px-0 py-0">
              <v-btn
                block depressed
                color="primary" class="blue darken-1"
                @click.stop="toggleDarkMode"
                :title="settings.darkMode ? 'Dark Mode: Off' : 'Dark Mode: On'"
              >
                <v-icon>{{ settings.darkMode ? 'mdi-lightbulb-off' : 'mdi-lightbulb-on' }}</v-icon>
              </v-btn>
            </v-col>
            <v-col class="px-2 py-0">
              <NotificationButton />
            </v-col>
            </v-row>
            <v-row
              class=""
            >
              <v-col 
              class="px-2 py-3"
              >
                <v-select
                  class="uppercase-text blue darken-2 pr-5 pl-5 pb-0 pt-5"
                  color="primary"
                  dense
                  prepend-icon="mdi-card-multiple"
                  v-model="selectedProject"
                  :items="availableProjects"
                  title="Select a project"
                  item-text="name"
                  item-value="id"
                  label="Project"
                  return-object
                  @change="update_selected_project"
                >
                  <template v-slot:selection="{ item }">
                    {{ item.name }}<span v-if="item.short_id" style="text-transform: none"> ({{ item.short_id }})</span>
                    <v-chip v-if="item.is_archived" x-small color="warning" class="ml-1" style="text-transform: none">Archived</v-chip>
                  </template>
                  <template v-slot:item="{ item }">
                    {{ item.name }}<span v-if="item.short_id" style="text-transform: none">&nbsp;({{ item.short_id }})</span>
                    <v-chip v-if="item.is_archived" x-small color="warning" class="ml-1" style="text-transform: none">Archived</v-chip>
                  </template>
                </v-select>
              </v-col>
            </v-row>
          </v-container>
        </div>

        <!--
          The main menu is no longer hardcoded: it is rendered from the configurable
          menu layout (defaultMenu.json from the landing-page-config ConfigMap,
          overridable via the Helm value global.landing_page_menu_b64). sidebarItems
          expands the layout by resolving externalSection(s) placeholders against
          the traefik-filtered externalWebpages store data. Role-based visibility
          still comes from the OPA policy data, but for grouped entries it is
          applied in sidebarItems rather than here, so that a group nobody may
          open disappears instead of showing an empty header.
        -->
        <v-list dense>
          <template v-for="(item, idx) in sidebarItems">
            <!-- single entry: internal link (e.g. Home, Extensions) or resolved
                 "webpage" iframe entry (authPath = OPA-checked target path) -->
            <v-list-item
              v-if="item.type === 'link' && (item.alwaysVisible || (isAuthenticated && _checkAuthR(policyData, item.authPath, currentUser)))"
              :key="'menu-' + idx"
              :to="item.to">
              <v-list-item-icon>
                <v-icon>{{ item.icon }}</v-icon>
              </v-list-item-icon>
              <v-list-item-content>
                <v-list-item-title>{{ item.label }}</v-list-item-title>
              </v-list-item-content>
            </v-list-item>
            <!-- group mixing internal links and iframe pages; children are
                 resolved AND policy-filtered in sidebarItems, and a group whose
                 children all dropped out is not in sidebarItems at all, so no
                 empty header can appear here -->
            <v-list-group
              v-else-if="item.type === 'group'"
              :key="'menu-' + idx"
              :prepend-icon="item.icon"
              :value="item.open === true">
              <template v-slot:activator>
                <v-list-item-title>{{ item.label }}</v-list-item-title>
              </template>
              <v-list-item dense
                v-for="(child, childIdx) in item.children"
                :key="'menu-' + idx + '-' + childIdx"
                :to="child.to"
                v-if="!mini"
              >
                <v-list-item-action></v-list-item-action>
                <v-list-item-title>{{ child.label }}</v-list-item-title>
                <v-list-item-icon>
                  <v-icon>{{ child.icon }}</v-icon>
                </v-list-item-icon>
              </v-list-item>
            </v-list-group>
            <!-- external webpage section (iframe views, e.g. Store/Meta/System) -->
            <v-list-group
              v-else-if="item.type === 'external' && isAuthenticated && checkAuthSection(policyData, item.section, currentUser)"
              :key="'menu-' + idx"
              :prepend-icon="item.section.icon">
              <template v-slot:activator>
                <v-list-item-title>{{ item.section.label }}</v-list-item-title>
              </template>
              <v-list-item dense
                v-if="
                  !mini &&
                  item.section.subSections &&
                  _checkAuthR(policyData, subSection.linkTo, currentUser)
                "
                v-for="(subSection, subSectionKey) in item.section.subSections"
                :key="'menu-' + idx + '-' + subSectionKey"
                :to="{
                  name: 'ew-section-view',
                  params: { ewSection: item.sectionKey, ewSubSection: subSectionKey },
                }">
                <v-list-item-action></v-list-item-action>
                <v-list-item-title v-text="subSection.label"></v-list-item-title>
              </v-list-item>
            </v-list-group>
          </template>
        </v-list>

        <!-- Sidebar bottom section -->
        <template v-slot:append>
          <v-container>
            <v-row class="pr-2 pb-2" v-if="!mini">
              <v-btn text href="/docs/faq_root.html" target="_blank" title="Help">
                <v-icon left size="24">mdi-help-circle</v-icon>
                Help
              </v-btn>
              <v-spacer></v-spacer>
              <v-btn icon @click="logout()" title="Log out">
                <v-icon>mdi-exit-to-app</v-icon>
              </v-btn>
            </v-row>
            <!-- <v-row class="px-2">
              &copy; DKFZ 2018 - DKFZ 2024
            </v-row> -->
            <v-row class="pa-2" v-else>
              <v-btn icon href="/docs/faq_root.html" target="_blank" title="Help">
                <v-icon >mdi-help-circle</v-icon>
              </v-btn>
            </v-row>
          </v-container>
        </template>

      </v-navigation-drawer>

      <v-main id="v-main-content">
        <router-view></router-view>
      </v-main>
    </v-app>
  </div>
</template>

<script lang="ts">
import Vue from "vue";
import VueCookies from 'vue-cookies';
Vue.use(VueCookies, { expires: '1d' })
import { mapGetters } from "vuex";
import httpClient from "@/common/httpClient.js";
import kaapanaApiService from "@/common/kaapanaApi.service";
import Settings from "@/components/Settings.vue";
import About from "@/components/About.vue";
import IdleTracker from "@/components/IdleTracker.vue";
import NotificationButton from "@/components/NotificationButton.vue";
import { settings as defaultSettings } from "@/static/defaultUIConfig";
import {
  CHECK_AVAILABLE_WEBSITES,
  LOAD_MENU,
  LOGIN,
  LOGOUT,
  LOAD_COMMON_DATA,
  GET_POLICY_DATA,
  GET_SELECTED_PROJECT,
  CLEAR_SELECTED_PROJECT,
  UPDATE_SELECTED_PROJECT,
} from "@/store/actions.type";
import { checkAuthR } from "@/utils/utils.js";

export default Vue.extend({
  name: "App",
  components: { Settings, IdleTracker, About, NotificationButton },
  data: () => ({
    drawer: true,
    federatedBackendAvailable: false,
    settings: defaultSettings,
    failedToFetchTraefik: false,
    mini: false,
  }),
  computed: {
    ...mapGetters([
      "currentUser",
      "isAuthenticated",
      "externalWebpages",
      "menu",
      "commonData",
      "policyData",
      "selectedProject",
      "availableProjects"
    ]),
    sidebarItems(): any[] {
      // Expands the configurable menu layout into a flat render list:
      // - "externalSection" items pin a named section from externalWebpages to a
      //   fixed position, an "externalSections" item renders all remaining
      //   (unpinned) sections — so dynamically registered sections (e.g. injected
      //   into the ConfigMap by platform extensions) still show up automatically.
      // - "webpage" items and group children referencing {section, subSection}
      //   resolve against externalWebpages, so single iframe pages can appear as
      //   top-level entries or be mixed with internal links inside one group.
      //   Unresolvable references are dropped — that keeps the traefik-route
      //   gating (entries disappear while the backing app is not installed).
      // Every produced entry carries authPath, the path checked against the OPA
      // policy data, so role-based visibility applies uniformly.
      // mapGetters properties are untyped on `this` inside Vue.extend
      const self = this as any;
      const menuItems: any[] = (self.menu && self.menu.items) || [];
      // The OPA check moved out of the template so that a group can be dropped
      // when it would render no child at all. checkAuthR reads user.roles
      // unconditionally, and this runs before login too, so both are guarded
      // here rather than by a v-if further down.
      const allowed = (authPath: any) => {
        if (!self.isAuthenticated || !self.currentUser || !self.currentUser.roles) {
          return false;
        }
        return checkAuthR(self.policyData, authPath, self.currentUser);
      };
      const resolveEntry = (entry: any) => {
        if (entry.section && entry.subSection) {
          const section = self.externalWebpages[entry.section];
          const sub =
            section && section.subSections ? section.subSections[entry.subSection] : null;
          if (!sub) return null; // not installed / traefik-filtered
          return {
            label: entry.label || sub.label,
            icon: entry.icon,
            to: {
              name: "ew-section-view",
              params: { ewSection: entry.section, ewSubSection: entry.subSection },
            },
            authPath: sub.linkTo,
          };
        }
        return { label: entry.label, icon: entry.icon, to: entry.to, authPath: entry.to };
      };
      // A section counts as placed once the layout mentions it at all: either
      // pinned whole, or entry-by-entry through "webpage" items and group
      // children. Without the latter, a layout that sorts single pages of a
      // section into its own groups would still get the entire section repeated
      // by the trailing "externalSections" catch-all.
      const pinned = new Set<string>();
      for (const item of menuItems) {
        if (item.type === "externalSection" && item.section) {
          pinned.add(item.section);
        } else if (item.type === "webpage" && item.section) {
          pinned.add(item.section);
        } else if (item.type === "group") {
          for (const child of item.items || []) {
            if (child.section) pinned.add(child.section);
          }
        }
      }
      const expanded: any[] = [];
      for (const item of menuItems) {
        if (item.type === "externalSection") {
          if (self.externalWebpages[item.section]) {
            expanded.push({
              type: "external",
              sectionKey: item.section,
              section: self.externalWebpages[item.section],
            });
          }
        } else if (item.type === "externalSections") {
          for (const [sectionKey, section] of Object.entries(self.externalWebpages)) {
            if (!pinned.has(sectionKey)) {
              expanded.push({ type: "external", sectionKey, section });
            }
          }
        } else if (item.type === "webpage") {
          // single iframe page as a top-level menu entry (e.g. Projects, Documentation)
          const resolved = resolveEntry(item);
          if (resolved) {
            expanded.push({ type: "link", ...resolved });
          }
        } else if (item.type === "group") {
          const children = (item.items || [])
            .map(resolveEntry)
            .filter(Boolean)
            .filter((child: any) => allowed(child.authPath));
          // Hide the whole group when no child survived — because the backing
          // apps are uninstalled, or because the user's roles reach none of
          // them. An administration group must not leave a bare header behind
          // for a user who may open nothing inside it.
          if (children.length) {
            expanded.push({
              type: "group",
              label: item.label,
              icon: item.icon,
              open: item.open === true,
              children,
            });
          }
        } else if (item.type === "link") {
          expanded.push({ ...item, authPath: item.to });
        }
      }
      return expanded;
    },
  },
  methods: {
    update_selected_project(newProject:any){
      this.$store.dispatch(UPDATE_SELECTED_PROJECT, newProject);
    },
    _checkAuthR(policyData: any, endpoint: string, currentUser: any): boolean {
      "Check if the user has a role that authorizes him to access the requested endpoint";
      return checkAuthR(policyData, endpoint, currentUser);
    },
    checkAuthSection(policyData: any, section: any, currentUser: any): boolean {
      "Check if the user has a role that grants access to any subsection of the section";
      let endpoints = Object.values(section.subSections).map(
        (subsection: any) => subsection.linkTo
      );
      return endpoints.some((endpoint: string) =>
        this._checkAuthR(policyData, endpoint, currentUser)
      );
    },
    changeMode(v: boolean) {
      this.settings["darkMode"] = v;
      localStorage["settings"] = JSON.stringify(this.settings);
      this.$vuetify.theme.dark = v;
      this.storeSettingsItemInDb("darkMode");
    },
    toggleDarkMode() {
      this.changeMode(!this.settings["darkMode"]);
    },
    login() {
      this.$store.dispatch(LOGIN).then(() => this.$router.push({ name: "home" }));
    },
    logout() {
      this.$store.dispatch(LOGOUT);
    },
    onIdle() {
      this.$store.dispatch(LOGOUT).then(() => {
        this.$router.push({ name: "" });
      });
    },
    updateSettings() {
      this.settings = JSON.parse(localStorage["settings"]);
      this.$vuetify.theme.dark = this.settings["darkMode"];
    },
    settingsResponseToObject(response: any[]) {
      let converted: Object = {};
      response.forEach((item) => {
        converted[item.key as keyof Object] = item.value;
      });
      return converted;
    },
    getSettingsFromDb() {
      kaapanaApiService
        .kaapanaApiGet("/settings")
        .then((response: any) => {
          let settingsFromDb = this.settingsResponseToObject(response.data);
          const updatedSettings = Object.assign({}, defaultSettings, settingsFromDb);
          localStorage["settings"] = JSON.stringify(updatedSettings);
        })
        .catch((err) => {
          console.log(err);
          localStorage["settings"] = JSON.stringify(defaultSettings);
        });
    },
    storeSettingsItemInDb(item_name: string) {
      if (item_name in this.settings) {
        let item = {
          key: item_name,
          value: this.settings[item_name as keyof Object],
        };
        kaapanaApiService
          .kaapanaApiPut("/settings/item", item)
          .then((response) => {
            // console.log(response);
          })
          .catch((err) => {
            console.log(err);
          });
      }
    },
  },
  beforeCreate() {
    this.$store.dispatch(CHECK_AVAILABLE_WEBSITES);
    // Load the configurable main-menu layout (falls back to the built-in default)
    this.$store.dispatch(LOAD_MENU);
    this.$store.dispatch(LOAD_COMMON_DATA);
    this.$store.dispatch(GET_POLICY_DATA);
    this.$store.dispatch(GET_SELECTED_PROJECT);
    if (!localStorage["settings"]) {
      localStorage["settings"] = JSON.stringify(defaultSettings);
    }
  },
  created() {
    this.$store.watch(
      () => this.$store.getters["isIdle"],
      (newValue, oldValue) => {
        if (newValue) {
          this.onIdle();
        }
      }
    );
    
    // Watch for changes in selectedProject and reload the page when it changes
    this.$store.watch(
      () => this.$store.getters.selectedProject,
      (newValue, oldValue) => {
        if (newValue !== oldValue) {
          const projectCookie = Vue.$cookies.get("Project");

          // If project cookie exists and the project doesn't match the cookie, set the cookies and reload
          if (newValue && projectCookie && projectCookie.name !== newValue.name) {
            Vue.$cookies.set("Project", { name: newValue.name, id: newValue.id });
            location.reload(); // Reload the page
          } else if (this.failedToFetchTraefik) {
            // for some cases selectedProject as well as Project-Name cookie sets
            // after already made request to traefik and failed to Fetch Traefic.
            // In such cases, a reload is required after setting the Project-Name cookie.
            location.reload(); // Reload the page
          }
        }
      }
    );

    this.$store.watch(
      () => this.$store.getters.availableProjects,
      (newProjects: [any]) => {
        let found = false;
        const selectedProject = this.$store.getters.selectedProject;
        const currentUser = this.$store.getters.currentUser;

        // if the user not a kaapana_admin, check if the selected
        // project is listed in the available project for the user.
        // if not, clear the selected project from store and localstoraga,
        // reset the selected project by reloading
        if (!currentUser.groups.includes("kaapana_admin")) {
          for (const project of newProjects) {
            if (project.id == selectedProject.id) {
              found = true;
              break;
            }
          }

          if (!found) {
            this.$store.dispatch(CLEAR_SELECTED_PROJECT);
            location.reload(); // Reload the page
          }
        }
      }
    );

    this.getSettingsFromDb();
    this.updateSettings();
  },
  mounted() {
    httpClient
      .get("/kaapana-backend/get-traefik-routes")
      .then((response: { data: {} }) => {
        this.federatedBackendAvailable = kaapanaApiService.checkUrl(
          response.data,
          "/kaapana-backend"
        );
      })
      .catch((error: any) => {
        this.failedToFetchTraefik = true;
        console.log("Something went wrong with traefik", error);
      });
  },
});
</script>

<style lang="scss">
#app {
  font-family: "Avenir", Helvetica, Arial, sans-serif;
  font-family: "Helvetica Neue", Helvetica, Arial, sans-serif;
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  //text-align: center;
  font-size: 14px;
  line-height: 1.42857143;
  color: #333;
}

.uppercase-text .v-input__control {
  text-transform: uppercase;
}

.logo-avatar .v-image {
  width: 75%;
  height: 75%;
  flex: none;
  margin: auto;
}

body {
  overflow: hidden;
}

.kaapana-iframe-container-side-navigation {
  height: 100vh;
}

.v-item-group.v-bottom-navigation {
  border-bottom-width: 1px;
  border-bottom-style: solid;
  border-bottom-color: rgba(0, 0, 0, 0.12);
  -moz-box-shadow: none !important;
  -webkit-box-shadow: none !important;
  box-shadow: none !important;
}

@media (min-width: 2100px) {
  .container--fluid {
    max-width: 2100px !important;
  }
}
</style>
