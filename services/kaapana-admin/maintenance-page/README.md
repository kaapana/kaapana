# maintenance-page

The maintenance page is the admin UI that works while the Kaapana platform is
down: during deployment, undeployment and maintenance. It runs in the admin
namespace and is served by nginx at `/maintenance`.

It has two sections:

- **Platforms**: install and uninstall platform charts (for example
  `kaapana-platform-chart`), and list the versions of a platform chart in a
  container registry. Platform rows have no links: kube-helm reports every
  ingress and NodePort of the whole platform as a link, and the platform's
  own UI is the site root.
- **Extensions**: the same view as `extensions-ui`'s "Applications and
  workflows": upload a chart or container, install, launch, uninstall and
  delete applications and workflows, and download the latest extensions. It
  differs only in what it talks to (see below).

Vue 3, Vuetify 3 and Vite, like the other Kaapana UIs. The app lives in
`docker/files/`.

## What it takes from `@kaapana/base-ui`, and what it keeps local

The page must work when the platform is not running, so it never calls
anything that assumes `kaapana-backend` or a project is reachable. That rules
out `base-ui`'s `useProjectStore` and `httpClient`: they resolve a project
from the URL and call the admin API. `useAuthStore` itself only calls
`/oauth2/userinfo`, which this page needs anyway, so it is used as-is — only
its `logout` is overridden, since that one goes to `/kaapana-backend/oidc-logout`
(see Auth below). The page depends on `@kaapana/base-ui` (the same `file:`
dependency every other Kaapana UI uses) for:

- `createKaapanaVuetify` for the theme, dark mode, fonts and notification
  styles (`src/plugins/vuetify.ts`) — no more hand-copied palette.
- `kaapanaIcons` for every icon name this page shares with the rest of the
  platform (`src/utils/icons.ts`, re-exported alongside the page's own
  `maintenanceIcons`).
- `useAuthStore` for sign-in state — see Auth below.
- `useShellSettings` to follow the portal's `settings` key (dark mode). The
  page only adds its own write of `darkMode` for its switch.

What the page still talks to directly:

| Needs                          | Uses                                                                      |
| ------------------------------ | ------------------------------------------------------------------------- |
| Chart list, install, uninstall | `kube-helm` (`/kube-helm-api/...`)                                        |
| Extension upload               | `kube-helm` (`filepond-upload`, then `import-container` for a `.tar`)     |
| User name, logout              | `oauth2-proxy` (`/oauth2/userinfo`, `/oauth2/sign_out`)                   |
| Name and version               | `commonData.json` from its own ConfigMap, served at `/maintenance/jsons/` |

An e2e test checks that the page calls nothing else.

## Deviations from the UI guidelines

- It has its own app bar, a left nav drawer (collapsible to a rail, like
  `portal-ui`'s own), account menu, dark-mode switch and footer, because it is
  not embedded in `portal-ui`. Dark mode reads and writes the same `settings`
  key as the portal.
- No persistent notifications and no `postViewDirty`: both need platform
  services.
- The documentation links of extensions point to `/docs`, which is only
  reachable while the platform runs.
- Chart parameter texts of type `doc` and `help` are HTML from the chart and
  are rendered as HTML.
- `application`, `workflow`, `experimental`, `stable` and `filter` in
  `src/utils/icons.ts` repeat values already duplicated in `extensions-ui`'s
  and `project-management-ui`'s own icon maps. A third copy, not promoted into
  `base-ui`, since that would mean changing those two other apps too.

## Auth

The page uses `base-ui`'s `useAuthStore` directly (`checkAuth()`,
`isAuthenticated`, `user`) — no local wrapper. The one override is `logout`:
`App.vue` defines its own, through `oauth2-proxy` to the Keycloak logout,
instead of calling `base-ui`'s `AuthService.logout()`, which goes to
`/kaapana-backend/oidc-logout` — a platform service this page cannot rely on.
The old 30-minute idle reload is gone. When a request returns 401, or HTML
instead of JSON (the login page), the page shows a "session expired" notice
with a reload button.

`vite.config.ts` lists `vue`, `vuetify`, `pinia`, `axios` and
`@kyvg/vue3-notification` under `resolve.dedupe`. Without it, `base-ui`'s own
copies of those packages (pulled in through its `file:` dependency) end up as
a second, separate instance from this page's own copies — harmless for plain
functions and constants, but `useAuthStore()` then runs against a different
Pinia than the one `createPinia()` set up here, which throws at startup.

## Code

| Path                           | Purpose                                                                   |
| ------------------------------ | ------------------------------------------------------------------------- |
| `src/App.vue`                  | App bar, nav drawer, account menu, session notice, footer, notifications. |
| `src/views/`                   | `PlatformsView.vue` and `ExtensionsView.vue`.                             |
| `src/composables/useCharts.ts` | Polling, version choice, install and uninstall flows of both views.       |
| `src/utils/charts.ts`          | Status, labels and parameter handling of the kube-helm chart list.        |
| `src/components/`              | Confirm, parameter, registry and failure dialogs, status, actions.        |
| `src/api/`                     | `kube-helm` calls, `commonData.json`, the axios instance.                 |
| `src/stores/`                  | Notifications (auth is `base-ui`'s `useAuthStore`).                       |
| `tests/e2e/`                   | Playwright suite against a mocked backend.                                |

## Develop and test

```bash
cd docker/files
npm ci
npm run dev           # Vite dev server; the backend calls need a proxy or mocks
npm run build         # type-check and build
npx playwright test   # e2e suite on port 4315
```

CI runs the suite in the `ui_e2e_tests` matrix (`maintenance-page`).

## Access

`auth-check`'s OPA policy (`auth-backend-chart/files/data.rego`) denies by
default and only grants the `admin` role a catch-all `^/.*`. Neither `user`
nor `project-manager` is granted `/maintenance` or the unscoped
`/kube-helm-api/platforms`, `/extensions`, `/helm-install-chart`,
`/helm-delete-chart`, `/update-extensions` or `/available-platforms`, so a
signed-in non-admin gets a 403 at the ingress before reaching this page or
kube-helm at all — the frontend does not need its own role check.

The portal's system menu has a "Maintenance" entry: the Ingress carries
`kaapana.ai/ui.*` annotations (`maintenance-page-chart/templates/service.yaml`)
with `kaapana.ai/ui.target: "tab"`, so it opens in a new tab instead of the
portal's iframe. The page can uninstall `portal-ui` and the rest of the
platform, which would take an embedding page down with it. The menu's own
`checkAuthR` visibility check reads the same policy data, so the entry is
admin-only.

"Custom…" on a platform opens the chart's parameters with the chart's
defaults. kube-helm has no way to return the current values without the
registry credentials, so the form sends only the fields the user changed. All
other settings keep their current values on the server.

## Known backend issues

Found during the UI check, not fixed here:

- `GET /kube-helm-api/available-platforms` takes the registry password
  (base64) in the query string, so it can end up in access logs.
- `POST /kube-helm-api/helm-install-chart` with `blocking: true` keeps the
  request open for the whole platform install. The page waits without a
  timeout.
- kube-helm never sets `successful: "no"`. The page shows a failed state when
  the Helm status is `failed`.
