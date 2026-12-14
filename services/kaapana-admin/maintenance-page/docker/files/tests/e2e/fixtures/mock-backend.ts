import type { Page, Route } from '@playwright/test'
import type { HelmDeployment, KaapanaChart } from '../../../src/api/kubeHelm'

export const VIEW_PATH = '/maintenance/'

export type Deployment = HelmDeployment
export type Chart = Omit<KaapanaChart, 'available_versions'> & {
  available_versions: Record<string, { deployments: Deployment[] }>
}

export function deployment(id: string, overrides: Partial<Deployment> = {}): Deployment {
  return {
    deployment_id: id,
    helm_status: 'deployed',
    helm_info: { namespace: 'default' },
    kube_status: ['Running'],
    links: [],
    ready: true,
    ...overrides,
  }
}

export function chart(
  name: string,
  overrides: Partial<Chart> = {},
  deployed: Record<string, Deployment[]> = {},
): Chart {
  const versions = overrides.versions ?? ['0.7.0']
  const available: Record<string, { deployments: Deployment[] }> = {}
  for (const v of versions) available[v] = { deployments: deployed[v] ?? [] }
  return {
    name,
    chart_name: name,
    releaseName: name,
    description: `${name} description`,
    kind: 'platform',
    keywords: [],
    version: versions[0],
    versions,
    available_versions: available,
    multiinstallable: 'no',
    experimental: 'no',
    resourceRequirement: 'cpu',
    extension_params: null,
    links: [],
    annotations: null,
    ...overrides,
  }
}

export interface MockData {
  user: { preferredUsername: string; groups: string[]; user: string } | null
  commonData: Record<string, string> | null
  platforms: Chart[]
  extensions: Chart[]
  registryTags: string[]
}

export function defaultMockData(): MockData {
  return {
    user: { preferredUsername: 'kaapana', groups: ['role:admin'], user: 'u-1' },
    commonData: { name: 'Kaapana platform', version: 'kaapana-admin-chart | Version: 0.7.0' },
    platforms: [
      chart('kaapana-platform-chart', {
        versions: ['0.7.1', '0.7.0'],
        keywords: ['kaapanaplatform'],
        extension_params: {
          hostname: { default: '', definition: 'FQDN of the server', type: 'string', value: '' },
          include_reverse_proxy: {
            default: false,
            definition: 'Separate traefik',
            type: 'bool',
            value: '',
          },
        },
      }),
      chart(
        'kaapana-legacy-platform',
        { versions: ['0.6.0'], keywords: ['kaapanaplatform'] },
        {
          '0.6.0': [deployment('kaapana-legacy-platform', { helm_info: { namespace: 'legacy' } })],
        },
      ),
      chart('kaapana-preview-platform', { experimental: 'yes', keywords: ['kaapanaplatform'] }),
    ],
    extensions: [
      chart('jupyterlab-chart', {
        kind: 'application',
        multiinstallable: 'yes',
        keywords: ['kaapanaapplication', 'kaapanamultiinstallable'],
        extension_params: {
          display_name: { default: '-', definition: 'Display name', type: 'string', value: '' },
        },
        annotations: { documentation: 'jupyterlab.html' },
      }),
      chart(
        'jupyterlab-chart-abcde',
        {
          chart_name: 'jupyterlab-chart',
          display_name: 'my-notebook',
          kind: 'application',
          multiinstallable: 'yes',
          keywords: ['kaapanaapplication', 'kaapanamultiinstallable'],
          links: ['/applications/project/admin/release/jupyterlab-chart-abcde'],
        },
        { '0.7.0': [deployment('jupyterlab-chart-abcde')] },
      ),
      chart('total-segmentator-workflow', {
        kind: 'dag',
        resourceRequirement: 'gpu',
        keywords: ['kaapanaworkflow'],
      }),
      chart(
        'radiomics-workflow',
        { kind: 'dag', keywords: ['kaapanaworkflow'], experimental: 'yes' },
        {
          '0.7.0': [deployment('radiomics-workflow', { ready: false, kube_status: ['Pending'] })],
        },
      ),
      chart(
        'broken-workflow',
        { kind: 'dag', keywords: ['kaapanaworkflow'] },
        {
          '0.7.0': [
            deployment('broken-workflow', {
              helm_status: 'failed',
              ready: false,
              kube_status: 'error',
            }),
          ],
        },
      ),
    ],
    registryTags: ['0.7.1', '0.7.0'],
  }
}

export interface Recorded {
  installs: unknown[]
  deletes: unknown[]
  registryQueries: URLSearchParams[]
  updates: number
  uploads: number
  imports: string[]
}

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
}

export async function installMockBackend(
  page: Page,
  data: MockData = defaultMockData(),
): Promise<Recorded> {
  const recorded: Recorded = {
    installs: [],
    deletes: [],
    registryQueries: [],
    updates: 0,
    uploads: 0,
    imports: [],
  }
  await page.route('**/oauth2/userinfo', (route) =>
    data.user ? json(route, data.user) : route.fulfill({ status: 401, body: '' }),
  )
  await page.route('**/maintenance/jsons/commonData.json', (route) =>
    data.commonData ? json(route, data.commonData) : route.fulfill({ status: 404, body: '' }),
  )
  await page.route('**/kube-helm-api/platforms', (route) => json(route, data.platforms))
  await page.route('**/kube-helm-api/extensions', (route) => json(route, data.extensions))
  await page.route('**/kube-helm-api/available-platforms?**', (route) => {
    recorded.registryQueries.push(new URL(route.request().url()).searchParams)
    return json(route, data.registryTags)
  })
  await page.route('**/kube-helm-api/update-extensions', (route) => {
    recorded.updates++
    return route.fulfill({ status: 202, body: 'Successfully updated the extensions' })
  })
  await page.route('**/kube-helm-api/filepond-upload**', (route) => {
    if (route.request().method() === 'POST') {
      recorded.uploads++
      return route.fulfill({ status: 200, contentType: 'text/plain', body: 'upload-1' })
    }
    return route.fulfill({ status: 204, body: '' })
  })
  await page.route('**/kube-helm-api/import-container?**', (route) => {
    recorded.imports.push(new URL(route.request().url()).searchParams.get('filename') ?? '')
    return route.fulfill({ status: 200, body: 'imported' })
  })
  await page.route('**/kube-helm-api/helm-install-chart', (route) => {
    recorded.installs.push(route.request().postDataJSON())
    return route.fulfill({ status: 200, body: 'Successfully installed' })
  })
  await page.route('**/kube-helm-api/helm-delete-chart', (route) => {
    recorded.deletes.push(route.request().postDataJSON())
    return route.fulfill({ status: 200, body: 'Started uninstalling' })
  })
  return recorded
}
