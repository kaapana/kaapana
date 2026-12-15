import { computed, reactive, ref, shallowRef } from 'vue'
import {
  deleteChart,
  installChart,
  type DeletePayload,
  type InstallPayload,
  type KaapanaChart,
} from '@/api/kubeHelm'
import { useNotifyStore } from '@/stores/notify'
import {
  chartLabel,
  chartState,
  deploymentOf,
  hasParams,
  installedVersion,
  isLaunchTemplate,
  isMultiInstallable,
  serialiseParams,
} from '@/utils/charts'
import { usePolling } from './usePolling'

export type ChartKind = 'platform' | 'extension'

interface Confirmation {
  title: string
  text: string
  consequence?: string
  confirmLabel: string
  destructive: boolean
  run: () => void
}

export function useCharts(kind: ChartKind, load: () => Promise<KaapanaChart[]>) {
  const notify = useNotifyStore()
  const charts = shallowRef<KaapanaChart[]>([])
  const loaded = ref(false)
  const loadError = ref<unknown>(null)
  const selectedVersions = reactive<Record<string, string>>({})
  const busy = reactive<Record<string, boolean>>({})

  const confirmOpen = ref(false)
  const confirmation = ref<Confirmation | null>(null)
  const paramsOpen = ref(false)
  const paramsChart = ref<KaapanaChart | null>(null)
  const paramsVersion = ref('')

  const noun = kind === 'platform' ? 'platform' : 'extension'

  async function refresh() {
    try {
      charts.value = await load()
      loadError.value = null
    } catch (error) {
      loadError.value = error
    } finally {
      loaded.value = true
    }
  }

  const polling = usePolling(refresh, 5_000)

  function versionOf(chart: KaapanaChart): string {
    return installedVersion(chart) ?? selectedVersions[chart.releaseName] ?? chart.version
  }

  function selectVersion(chart: KaapanaChart, version: string) {
    selectedVersions[chart.releaseName] = version
  }

  const rows = computed(() =>
    charts.value.map((chart) => {
      const version = versionOf(chart)
      return {
        chart,
        key: chart.releaseName,
        label: chartLabel(chart),
        version,
        locked:
          installedVersion(chart) !== undefined ||
          (isMultiInstallable(chart) && !isLaunchTemplate(chart)),
        state: chartState(chart, version),
        deployment: deploymentOf(chart, version),
      }
    }),
  )

  function installLabel(chart: KaapanaChart) {
    return isMultiInstallable(chart) ? 'Launch' : 'Install'
  }

  function removeLabel(chart: KaapanaChart) {
    return isMultiInstallable(chart) ? 'Delete' : 'Uninstall'
  }

  async function runInstall(
    chart: KaapanaChart,
    version: string,
    values?: Record<string, unknown>,
  ) {
    const payload: InstallPayload = { name: chart.name, version, keywords: chart.keywords }
    if (kind === 'platform') {
      payload.platforms = 'true'
      payload.blocking = 'true'
    }
    if (values && Object.keys(values).length > 0) payload.extension_params = serialiseParams(values)
    busy[chart.releaseName] = true
    try {
      const message = await installChart(payload)
      notify.success(`${installLabel(chart)} of ${chart.name} ${version} started`, message)
    } catch (error) {
      notify.failure(
        `Could not ${installLabel(chart).toLowerCase()} ${chart.name} ${version}`,
        error,
      )
    } finally {
      busy[chart.releaseName] = false
      void polling.refresh()
    }
  }

  async function runRemove(chart: KaapanaChart, version: string, force: boolean) {
    const payload: DeletePayload = {
      release_name: chart.releaseName,
      release_version: version,
      helm_command_addons: force ? '--no-hooks' : '',
    }
    if (kind === 'platform') {
      const namespace = deploymentOf(chart, version)?.helm_info?.namespace
      if (namespace) payload.helm_namespace = namespace
      payload.platforms = true
    }
    busy[chart.releaseName] = true
    try {
      const message = await deleteChart(payload)
      notify.success(`${removeLabel(chart)} of ${chartLabel(chart)} started`, message)
    } catch (error) {
      notify.failure(`Could not ${removeLabel(chart).toLowerCase()} ${chartLabel(chart)}`, error)
    } finally {
      busy[chart.releaseName] = false
      void polling.refresh()
    }
  }

  function ask(next: Confirmation) {
    confirmation.value = next
    confirmOpen.value = true
  }

  function install(chart: KaapanaChart) {
    const version = versionOf(chart)
    if (kind === 'platform') {
      ask({
        title: `Install platform ${chart.name} ${version}?`,
        text: 'This deploys all services of the platform, using the settings already configured on this server.',
        consequence: 'It can take several minutes until the platform is available.',
        confirmLabel: 'Install platform',
        destructive: false,
        run: () => void runInstall(chart, version),
      })
      return
    }
    if (hasParams(chart)) {
      paramsChart.value = chart
      paramsVersion.value = version
      paramsOpen.value = true
      return
    }
    void runInstall(chart, version)
  }

  function installCustom(chart: KaapanaChart) {
    paramsChart.value = chart
    paramsVersion.value = versionOf(chart)
    paramsOpen.value = true
  }

  function submitParams(values: Record<string, unknown>) {
    if (paramsChart.value) void runInstall(paramsChart.value, paramsVersion.value, values)
  }

  function remove(chart: KaapanaChart, force = false) {
    const version = versionOf(chart)
    const label = chartLabel(chart)
    const namespace = deploymentOf(chart, version)?.helm_info?.namespace
    const action = removeLabel(chart)
    const forceNote = force
      ? 'Helm hooks are skipped, so the cleanup jobs of the chart do not run. Use this only when an installation is stuck.'
      : undefined
    const multi = isMultiInstallable(chart)
    ask({
      title: `${force ? `Force ${action.toLowerCase()}` : action} ${multi ? '' : `${noun} `}${label}?`,
      text: multi
        ? `This deletes the launched instance ${chart.releaseName}.`
        : `This removes the Helm release ${chart.releaseName} (version ${version})${namespace ? ` from namespace ${namespace}` : ''}. Its services stop until it is installed again.`,
      consequence: forceNote,
      confirmLabel: `${force ? `Force ${action.toLowerCase()}` : action} ${multi ? 'instance' : noun}`,
      destructive: true,
      run: () => void runRemove(chart, version, force),
    })
  }

  function onConfirm() {
    confirmation.value?.run()
  }

  return {
    charts,
    rows,
    loaded,
    loadError,
    busy,
    refresh: polling.refresh,
    selectVersion,
    install,
    installCustom,
    remove,
    installLabel,
    removeLabel,
    confirmOpen,
    confirmation,
    onConfirm,
    paramsOpen,
    paramsChart,
    paramsVersion,
    submitParams,
  }
}
