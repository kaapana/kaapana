import { http } from './http'

const BASE = '/kube-helm-api'

export interface HelmDeployment {
  deployment_id: string
  helm_status: string
  helm_info: { namespace: string } & Record<string, unknown>
  kube_status: string[] | string | null
  links: string[]
  ready: boolean
}

export interface ExtensionParam {
  type?: string
  default?: unknown
  value?: unknown
  definition?: string
  help?: string
  title?: string
  html?: string
  required?: boolean
}

export interface KaapanaChart {
  name: string
  chart_name: string
  releaseName: string
  display_name?: string
  description: string
  kind: string
  keywords: string[]
  version: string
  versions: string[]
  available_versions: Record<string, { deployments: HelmDeployment[] }> | null
  multiinstallable: string
  experimental: string
  resourceRequirement?: string
  extension_params?: Record<string, ExtensionParam> | null
  links?: string[] | null
  annotations?: Record<string, string> | null
}

export interface InstallPayload {
  name: string
  version: string
  keywords: string[]
  platforms?: 'true'
  blocking?: 'true'
  extension_params?: Record<string, unknown>
}

export interface DeletePayload {
  release_name: string
  release_version: string
  helm_command_addons: string
  helm_namespace?: string
  platforms?: boolean
}

export interface RegistryQuery {
  container_registry_url?: string
  platform_name: string
  encoded_auth?: string
  auth_url?: string
}

export async function listPlatforms(): Promise<KaapanaChart[]> {
  return (await http.get<KaapanaChart[] | null>(`${BASE}/platforms`)).data ?? []
}

export async function listExtensions(): Promise<KaapanaChart[]> {
  return (await http.get<KaapanaChart[] | null>(`${BASE}/extensions`)).data ?? []
}

export async function updateExtensions(): Promise<void> {
  await http.get(`${BASE}/update-extensions`, { timeout: 0, responseType: 'text' })
}

export async function importContainer(filename: string): Promise<void> {
  await http.get(`${BASE}/import-container`, {
    params: { filename },
    timeout: 120_000,
    responseType: 'text',
  })
}

export async function installChart(payload: InstallPayload): Promise<string> {
  return (
    await http.post<string>(`${BASE}/helm-install-chart`, payload, {
      timeout: 0,
      responseType: 'text',
    })
  ).data
}

export async function deleteChart(payload: DeletePayload): Promise<string> {
  return (
    await http.post<string>(`${BASE}/helm-delete-chart`, payload, {
      timeout: 0,
      responseType: 'text',
    })
  ).data
}

export async function availablePlatformVersions(query: RegistryQuery): Promise<string[]> {
  const params = Object.fromEntries(
    Object.entries(query).filter(([, v]) => v !== undefined && v !== ''),
  )
  return (await http.get<string[]>(`${BASE}/available-platforms`, { params, timeout: 60_000 })).data
}
