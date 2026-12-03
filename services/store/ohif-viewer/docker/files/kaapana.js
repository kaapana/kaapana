var hostname = window.location.href.split('//')[1].split('/')[0]
console.log('Hostname: ' + hostname)
var mode = new URLSearchParams(window.location.search).get('mode') || 'default'
console.log('Mode: ' + mode)

// The viewer URL decides the project scope: served under
// /project/<id>/ohif/ (the portal-ui shell links it that way), DICOMweb
// requests target the project-scoped dicom-web-filter route. Without the
// prefix the plain, unscoped route is used.
var projectPrefix = (window.location.pathname.match(/^\/project\/[^/]+/) || [''])[0]
console.log('Project prefix: ' + (projectPrefix || '(none)'))
var dicomWebFilterRoot = 'https://' + hostname + projectPrefix + '/dicom-web-filter'

const hotkeys = [
  {
    commandName: 'incrementActiveViewport',
    label: 'Next Viewport',
    keys: ['right'],
  },
  {
    commandName: 'decrementActiveViewport',
    label: 'Previous Viewport',
    keys: ['left'],
  },
  // Supported Keys: https://craig.is/killing/mice
  // ~ Cornerstone Extension
  { commandName: 'rotateViewportCW', label: 'Rotate Right', keys: ['r'] },
  { commandName: 'rotateViewportCCW', label: 'Rotate Left', keys: ['l'] },
  { commandName: 'invertViewport', label: 'Invert', keys: ['i'] },
  {
    commandName: 'flipViewportVertical',
    label: 'Flip Horizontally',
    keys: ['h'],
  },
  {
    commandName: 'flipViewportHorizontal',
    label: 'Flip Vertically',
    keys: ['v'],
  },
  { commandName: 'scaleUpViewport', label: 'Zoom In', keys: ['+'] },
  { commandName: 'scaleDownViewport', label: 'Zoom Out', keys: ['-'] },
  { commandName: 'fitViewportToWindow', label: 'Zoom to Fit', keys: ['='] },
  { commandName: 'resetViewport', label: 'Reset', keys: ['space'] },
  // clearAnnotations
  { commandName: 'nextImage', label: 'Next Image', keys: ['down'] },
  { commandName: 'previousImage', label: 'Previous Image', keys: ['up'] },
  // firstImage
  // lastImage
  {
    commandName: 'previousViewportDisplaySet',
    label: 'Previous Series',
    keys: ['pagedown'],
  },
  {
    commandName: 'nextViewportDisplaySet',
    label: 'Next Series',
    keys: ['pageup'],
  },
  // ~ Cornerstone Tools
  { commandName: 'setZoomTool', label: 'Zoom', keys: ['z'] },
  // ~ Window level presets
  {
    commandName: 'windowLevelPreset1',
    label: 'W/L Preset 1',
    keys: ['1'],
  },
  {
    commandName: 'windowLevelPreset2',
    label: 'W/L Preset 2',
    keys: ['2'],
  },
  {
    commandName: 'windowLevelPreset3',
    label: 'W/L Preset 3',
    keys: ['3'],
  },
  {
    commandName: 'windowLevelPreset4',
    label: 'W/L Preset 4',
    keys: ['4'],
  },
  {
    commandName: 'windowLevelPreset5',
    label: 'W/L Preset 5',
    keys: ['5'],
  },
  {
    commandName: 'windowLevelPreset6',
    label: 'W/L Preset 6',
    keys: ['6'],
  },
  {
    commandName: 'windowLevelPreset7',
    label: 'W/L Preset 7',
    keys: ['7'],
  },
  {
    commandName: 'windowLevelPreset8',
    label: 'W/L Preset 8',
    keys: ['8'],
  },
  {
    commandName: 'windowLevelPreset9',
    label: 'W/L Preset 9',
    keys: ['9'],
  },
]

const sharedDataSources = [
  {
    friendlyName: 'KAAPANA',
    namespace: '@ohif/extension-default.dataSourcesModule.dicomweb',
    sourceName: 'dicomweb',
    configuration: {
      name: 'DicomWebFilter',
      qidoRoot: dicomWebFilterRoot,
      wadoRoot: dicomWebFilterRoot,
      stowRoot: dicomWebFilterRoot,
      qidoSupportsIncludeField: true,
      supportsReject: true,
      imageRendering: 'wadors',
      thumbnailRendering: 'wadors',
      enableStudyLazyLoad: true,
      supportsFuzzyMatching: true,
      supportsWildcard: true,
    },
  },
]

// Different configs based on mode
const configVariants = {
  default: {
    hotkeys: hotkeys,
    showHeader: true,
    showLeftPanel: true,
    showRightPanel: true,
    showStudyList: true,
  },
  iframe: {
    showHeader: false,
    showLeftPanel: false,
    showRightPanel: false,
    showStudyList: false,
  },
}

const selected = configVariants[mode] || configVariants.default

window.config = {
  routerBasename: projectPrefix + '/ohif/',
  defaultDataSourceName: 'dicomweb',
  extensions: [],
  modes: [],
  investigationalUseDialog: {
    option: 'never',
  },
  allowMultiSelectExport: true,
  disableConfirmationPrompts: true,
  dataSources: sharedDataSources,
  whiteLabeling: {
    createLogoComponentFn: function (React) {
      return React.Fragment
    },
  },
  ...selected,
}

const runtimePluginRoots = [projectPrefix + '/nninteractive/plugins']

async function loadRuntimePlugins(root) {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 3000)
  try {
    const response = await fetch(root + '/manifest.json', {
      cache: 'no-store',
      credentials: 'include',
      signal: controller.signal,
    })
    if (!response.ok) {
      return { extensions: [], modes: [] }
    }
    const manifest = await response.json()
    const resolve = (descriptor) => ({
      ...descriptor,
      importPath: root + '/' + descriptor.importPath,
    })
    return {
      extensions: (manifest.extensions || []).map(resolve),
      modes: (manifest.modes || []).map(resolve),
    }
  } catch (error) {
    return { extensions: [], modes: [] }
  } finally {
    clearTimeout(timeout)
  }
}

const staticConfig = window.config

window.config = Object.assign(async function () {
  const plugins = await Promise.all(runtimePluginRoots.map(loadRuntimePlugins))
  return {
    ...staticConfig,
    extensions: [...staticConfig.extensions, ...plugins.flatMap((plugin) => plugin.extensions)],
    modes: [...staticConfig.modes, ...plugins.flatMap((plugin) => plugin.modes)],
  }
}, staticConfig)
