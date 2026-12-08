export interface Repository {
  name: string
  description: string
  repository_url: string
  id: string
  built_in: boolean
}

export interface CreateRepositoryRequest {
  name: string
  description?: string
  repository_url: string
  username: string
  password: string
}

export interface UpdateRepositoryRequest {
  name?: string
  description?: string
  repository_url?: string
  username?: string
  password?: string
}

export type ExtensionStatus =
  | 'pending'
  | 'pulling'
  | 'pulling_failed'
  | 'installing'
  | 'installing_failed'
  | 'installed'
  | 'uninstalling'
  | 'uninstalled'
  | 'uninstalling_failed'
  | 'updating'
  | 'update_failed'

export type ContentStatus =
  | 'pending'
  | 'installing'
  | 'installation_failed'
  | 'installed'
  | 'uninstalling'
  | 'uninstallation_failed'
  | 'uninstalled'
  | 'updating'
  | 'update_failed'

export interface ContentFile {
  path: string
}

export interface ExtensionContent {
  name: string
  contentType: string
  files: ContentFile[]
}

export interface ExtensionAuthor {
  name: string
  email?: string | null
}

export interface RuntimeRequirements {
  gpu?: boolean | null
  memory?: string | null
  cpu?: number | null
}

export interface ExtensionManifest {
  id: string
  name: string
  displayName: string
  description: string
  maturity: 'experimental' | 'stable'
  documentation?: string | null
  runtimeRequirements?: RuntimeRequirements | null
  authors?: ExtensionAuthor[] | null
  license?: string | null
  tags?: string[] | null
  version: string
  contents: ExtensionContent[]
  dependencies: unknown[]
}

export interface ExtensionManifestResponse {
  repository_id: string
  tag: string
  manifest: ExtensionManifest
}

export interface UploadLimits {
  max_bytes: number
}

export interface InstalledContent {
  name: string
  content_type: string
  status: ContentStatus
  location?: string | null
  applied_version?: string | null
}

export interface PendingUpdate {
  repository_id: string
  tag: string
  manifest: ExtensionManifest
}

export interface InstalledExtension {
  id: string
  repository_id: string | null
  repository_name: string
  repository_url: string
  tag: string
  manifest: ExtensionManifest
  pending_update?: PendingUpdate | null
  status: ExtensionStatus
  contents: InstalledContent[]
}
