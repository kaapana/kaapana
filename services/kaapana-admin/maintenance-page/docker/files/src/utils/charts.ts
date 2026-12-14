import type { ExtensionParam, HelmDeployment, KaapanaChart } from '@/api/kubeHelm'

export type ChartState = 'available' | 'pending' | 'ready' | 'failed'

export function isMultiInstallable(chart: KaapanaChart): boolean {
  return chart.multiinstallable === 'yes'
}

export function isLaunchTemplate(chart: KaapanaChart): boolean {
  return isMultiInstallable(chart) && chart.chart_name === chart.releaseName
}

export function installedVersion(chart: KaapanaChart): string | undefined {
  if (isLaunchTemplate(chart)) return undefined
  return chart.versions.find((v) => (chart.available_versions?.[v]?.deployments.length ?? 0) > 0)
}

export function deploymentOf(chart: KaapanaChart, version: string): HelmDeployment | undefined {
  if (isLaunchTemplate(chart)) return undefined
  return chart.available_versions?.[version]?.deployments[0]
}

export function chartState(chart: KaapanaChart, version: string): ChartState {
  const deployment = deploymentOf(chart, version)
  if (!deployment) return 'available'
  if (deployment.helm_status?.toLowerCase() === 'failed') return 'failed'
  return deployment.ready ? 'ready' : 'pending'
}

function capitalize(value: string): string {
  return value.charAt(0).toUpperCase() + value.slice(1)
}

export function helmStatusText(deployment: HelmDeployment | undefined): string {
  return deployment?.helm_status ? capitalize(deployment.helm_status) : ''
}

export function kubeStatusText(deployment: HelmDeployment | undefined): string {
  const status = deployment?.kube_status
  if (!status) return ''
  if (typeof status === 'string') return capitalize(status)
  const counts = new Map<string, number>()
  for (const entry of status) {
    const key = capitalize(String(entry))
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }
  if (status.length > 3) return [...counts].map(([k, n]) => `${k}: ${n}`).join(', ')
  return status.map((s) => capitalize(String(s))).join(', ')
}

export function stateLabel(state: ChartState): string {
  return {
    available: 'Not installed',
    pending: 'Starting',
    ready: 'Running',
    failed: 'Failed',
  }[state]
}

export function chartLabel(chart: KaapanaChart): string {
  const displayName = (chart.display_name ?? '').trim()
  if (displayName !== '' && displayName !== '-') return displayName
  return chart.annotations?.['ui-visible-name'] ?? chart.releaseName
}

export function linkHref(link: string): string {
  return /^:\d+/.test(link)
    ? `${window.location.protocol}//${window.location.hostname}${link}`
    : link
}

export const FORM_PARAM_TYPES = ['string', 'bool', 'boolean', 'list_single', 'list_multi'] as const

export function hasParams(chart: KaapanaChart): boolean {
  return Object.keys(chart.extension_params ?? {}).length > 0
}

export function initialParamValues(
  params: Record<string, ExtensionParam>,
): Record<string, unknown> {
  const values: Record<string, unknown> = {}
  for (const [key, param] of Object.entries(params)) {
    if (!param.type || !(FORM_PARAM_TYPES as readonly string[]).includes(param.type)) continue
    if (param.type === 'list_multi') {
      values[key] = Array.isArray(param.default) ? [...param.default] : []
    } else if (param.type === 'bool' || param.type === 'boolean') {
      values[key] = param.default === true || param.default === 'true'
    } else {
      values[key] = param.default ?? (param.type === 'list_single' ? null : '')
    }
  }
  return values
}

export function serialiseParams(values: Record<string, unknown>): Record<string, unknown> {
  const result: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(values)) {
    result[key] = Array.isArray(value) ? value.map(String).join(',') : value
  }
  return result
}
