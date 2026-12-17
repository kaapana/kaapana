import { kaapanaIcons } from '@kaapana/base-ui'

// Platform-wide actions use the shared icon map from base-ui.
export { kaapanaIcons }

// Icons for this view's own vocabulary.
export const maintenanceIcons = {
  platform: 'mdi-monitor-dashboard',
  extensions: 'mdi-puzzle',
  registry: 'mdi-cloud-search-outline',
  // Same chart vocabulary as extensions-ui's and project-management-ui's own
  // icon maps (kube-helm's "application" vs "workflow" chart kind, and its
  // "experimental" maturity) — kept as a third local copy rather than
  // promoted into base-ui's kaapanaIcons, since that would mean editing those
  // two other apps too.
  application: 'mdi-application-outline',
  workflow: 'mdi-gamepad-variant',
  experimental: 'mdi-test-tube',
  stable: 'mdi-check-decagram',
  filter: 'mdi-filter',
} as const
