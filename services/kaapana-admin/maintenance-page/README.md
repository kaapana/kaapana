# maintenance-page

The maintenance page is the admin UI that works while the Kaapana platform is
down: during deployment, undeployment and maintenance. It runs in the admin
namespace and is served by nginx at `/maintenance`.

It has two sections:

- **Platforms**: install and uninstall platform charts (for example
  `kaapana-platform-chart`), and list the versions of a platform chart in a
  container registry.
- **Extensions**: install, launch, uninstall and delete applications and
  workflows, and start the download of new extensions.

Vue 3, Vuetify 3 and Vite, like the other Kaapana UIs. The app lives in
`docker/files/`.

## Why it does not use `@kaapana/base-ui`

The page must work when the platform is not running. So it only talks to
services in the admin namespace and ships everything it needs itself:

| Needs                          | Uses                                                                      |
| ------------------------------ | ------------------------------------------------------------------------- |
| Chart list, install, uninstall | `kube-helm` (`/kube-helm-api/...`)                                        |
| User name, logout              | `oauth2-proxy` (`/oauth2/userinfo`, `/oauth2/sign_out`)                   |
| Name and version               | `commonData.json` from its own ConfigMap, served at `/maintenance/jsons/` |

Theme colours, the icon names and the Roboto typeface are local copies of the
`base-ui` values (`src/utils/theme.ts`, `src/utils/icons.ts`). Keep them in sync
when `base-ui` changes. An e2e test checks that the page calls nothing else.

## Deviations from the UI guidelines

- It has its own app bar, section tabs, account menu, dark-mode switch and
  footer, because it is not embedded in `portal-ui`. Dark mode reads and writes
  the same `settings` key as the portal.
- No persistent notifications and no `postViewDirty`: both need platform
  services.
- The documentation links of extensions point to `/docs`, which is only
  reachable while the platform runs.
- Chart parameter texts of type `doc` and `help` are HTML from the chart and
  are rendered as HTML.

## Auth

The page follows the `base-ui` auth store: a Pinia store reads
`/oauth2/userinfo`. Logout goes through `oauth2-proxy` to the Keycloak logout,
not through `/kaapana-backend/oidc-logout`, which is a platform service. The old
30-minute idle reload is gone. When a request returns 401, or HTML instead of
JSON (the login page), the page shows a "session expired" notice with a reload
button.

## Code

| Path                           | Purpose                                                             |
| ------------------------------ | ------------------------------------------------------------------- |
| `src/App.vue`                  | App bar, tabs, account menu, session notice, footer, notifications. |
| `src/views/`                   | `PlatformsView.vue` and `ExtensionsView.vue`.                       |
| `src/composables/useCharts.ts` | Polling, version choice, install and uninstall flows of both views. |
| `src/utils/charts.ts`          | Status, labels and parameter handling of the kube-helm chart list.  |
| `src/components/`              | Confirm, parameter, registry and failure dialogs, status, actions.  |
| `src/api/`                     | `kube-helm` calls, `commonData.json`, the axios instance.           |
| `src/stores/`                  | Auth and notifications.                                             |
| `tests/e2e/`                   | Playwright suite against a mocked backend.                          |

## Develop and test

```bash
cd docker/files
npm ci
npm run dev           # Vite dev server; the backend calls need a proxy or mocks
npm run build         # type-check and build
npx playwright test   # e2e suite on port 4315
```

CI runs the suite in the `ui_e2e_tests` matrix (`maintenance-page`).

## Known backend issues

Found during the UI check, not fixed here:

- `GET /kube-helm-api/available-platforms` takes the registry password
  (base64) in the query string, so it can end up in access logs. kube-helm also
  logs the registry token response.
- `POST /kube-helm-api/helm-install-chart` with `blocking: true` keeps the
  request open for the whole platform install. The page waits without a
  timeout.
- kube-helm never sets `successful: "no"`. The page shows a failed state when
  the Helm status is `failed`.
