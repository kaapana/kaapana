import type { ExtensionManifest } from '@/shared/types/apiSchemas'

export function presentMaturity(maturity: ExtensionManifest['maturity']): {
  label: string
  color: string
} {
  return maturity === 'stable'
    ? { label: 'Stable', color: 'success' }
    : { label: 'Experimental', color: 'warning' }
}

export function presentRequirements(manifest: ExtensionManifest): string[] {
  const requirements = manifest.runtimeRequirements
  if (!requirements) return []
  const labels: string[] = []
  if (requirements.gpu) labels.push('GPU')
  if (requirements.cpu) labels.push(`${requirements.cpu} CPU`)
  if (requirements.memory) labels.push(`${requirements.memory} memory`)
  return labels
}
