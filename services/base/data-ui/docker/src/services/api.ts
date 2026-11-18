import axios, { isAxiosError } from 'axios'
import type {
  ArtifactPruneResponse,
  DataEntity,
  EntityIndexSnapshot,
  EntityLink,
  EntityLinkCounts,
  EntityLinkCreate,
  MetadataEntry,
  MetadataFieldListResponse,
  MetadataFieldValuesResponse,
  MetadataSchemaRecord,
  PaginatedResult,
  QueryRequest,
  QueryResponse,
  QueryIndexRequest,
  StorageCoordinate,
} from '@/types/domain'

const configuredBaseUrl = import.meta.env.VITE_API_BASE_URL?.trim()

const api = axios.create({
  // Use configured base URL when provided, otherwise rely on same-origin relative paths via Vite proxy
  baseURL: configuredBaseUrl || undefined,
})

// The backend's reason is in FastAPI's `detail` (a string, or a list of
// validation errors); without this every failure reads "Request failed with
// status code 4xx".
api.interceptors.response.use(undefined, (error: unknown) => {
  if (isAxiosError<{ detail?: unknown }>(error)) {
    const detail = error.response?.data?.detail
    const message = Array.isArray(detail)
      ? detail
          .map((entry: { msg?: unknown }) => entry?.msg)
          .filter(Boolean)
          .join('; ')
      : detail
    if (typeof message === 'string' && message) {
      error.message = message
    }
  }
  return Promise.reject(error)
})

function buildAbsoluteUrl(path: string): string {
  const configuredBase = configuredBaseUrl?.trim()

  if (configuredBase && typeof window !== 'undefined') {
    // Ensure base ends with '/' so path segments are appended, not replaced
    const baseWithSlash = configuredBase.endsWith('/') ? configuredBase : configuredBase + '/'
    const safePath = path.startsWith('/') ? path.slice(1) : path
    const url = new URL(baseWithSlash + safePath, window.location.origin)
    return url.toString()
  }

  if (typeof window !== 'undefined') {
    return new URL(path, window.location.origin).toString()
  }

  // Fallback for non-browser environments
  return path
}

export async function fetchEntity(entityId: string): Promise<DataEntity> {
  const { data } = await api.get<DataEntity>(`/v1/entities/${entityId}`)
  return data
}

export function buildArtifactUrl(entityId: string, metadataKey: string, artifactId: string): string {
  const path = `/v1/entities/${encodeURIComponent(entityId)}/metadata/${encodeURIComponent(metadataKey)}/artifacts/${encodeURIComponent(artifactId)}`
  return buildAbsoluteUrl(path)
}

export async function executeQuery(payload: QueryRequest): Promise<QueryResponse> {
  const { data } = await api.post<QueryResponse>('/v1/entities/query', payload)
  return data
}

export async function createEntity(payload: {
  id: string
  storage_coordinates?: StorageCoordinate[]
  metadata: MetadataEntry[]
}): Promise<DataEntity> {
  // POST /entities only creates: an id that exists already answers 409.
  const body = {
    id: payload.id,
    storage_coordinates: payload.storage_coordinates ?? [],
    metadata: payload.metadata,
  }
  const { data } = await api.post<DataEntity>('/v1/entities', body)
  return data
}

export async function deleteEntity(entityId: string): Promise<void> {
  await api.delete(`/v1/entities/${encodeURIComponent(entityId)}`)
}

export async function deleteMetadata(entityId: string, key: string): Promise<DataEntity> {
  const { data } = await api.delete<DataEntity>(
    `/v1/entities/${encodeURIComponent(entityId)}/metadata/${encodeURIComponent(key)}`,
  )
  return data
}

export async function saveMetadata(entityId: string, entry: MetadataEntry): Promise<DataEntity> {
  const { data } = await api.post<DataEntity>(`/v1/entities/${encodeURIComponent(entityId)}/metadata`, entry)
  return data
}

export async function fetchEntityIdPage(params?: {
  limit?: number
  cursor?: string | null
}): Promise<PaginatedResult<string>> {
  const { limit, cursor } = params ?? {}
  const { data } = await api.get<PaginatedResult<string>>('/v1/entities', {
    params: {
      limit,
      cursor,
    },
  })
  return data
}

export async function fetchEntityIdIndex(): Promise<EntityIndexSnapshot> {
  const { data } = await api.get<EntityIndexSnapshot>('/v1/entities/index/full')
  return data
}

export async function fetchQueryIdIndex(payload: QueryIndexRequest): Promise<EntityIndexSnapshot> {
  const { data } = await api.post<EntityIndexSnapshot>('/v1/entities/query/index', payload)
  return data
}

export async function fetchEntityRecordsPage(params?: {
  limit?: number
  cursor?: string | null
}): Promise<PaginatedResult<DataEntity>> {
  const { limit, cursor } = params ?? {}
  const { data } = await api.get<PaginatedResult<DataEntity>>('/v1/entities/records', {
    params: {
      limit,
      cursor,
    },
  })
  return data
}

export async function listMetadataSchemas(): Promise<string[]> {
  const { data } = await api.get<string[]>('/v1/metadata/keys')
  return data
}

export async function fetchMetadataSchemaRecord(key: string): Promise<MetadataSchemaRecord> {
  const { data } = await api.get<MetadataSchemaRecord>(`/v1/metadata/keys/${encodeURIComponent(key)}`)
  return data
}

export async function saveMetadataSchema(key: string, schema: Record<string, unknown>): Promise<void> {
  await api.post(`/v1/metadata/keys/${encodeURIComponent(key)}`, schema)
}

export async function deleteMetadataSchema(key: string): Promise<void> {
  await api.delete(`/v1/metadata/keys/${encodeURIComponent(key)}`)
}

export async function listMetadataFields(key: string): Promise<MetadataFieldListResponse> {
  const { data } = await api.get<MetadataFieldListResponse>(`/v1/metadata/keys/${encodeURIComponent(key)}/fields`)
  return data
}

export async function fetchMetadataFieldValues(key: string, path: string): Promise<MetadataFieldValuesResponse> {
  const { data } = await api.get<MetadataFieldValuesResponse>(
    `/v1/metadata/keys/${encodeURIComponent(key)}/field-values`,
    {
      params: { path },
    },
  )
  return data
}

export async function pruneArtifacts(): Promise<ArtifactPruneResponse> {
  const { data } = await api.post<ArtifactPruneResponse>('/v1/artifacts/prune')
  return data
}

export async function createLink(sourceId: string, body: EntityLinkCreate): Promise<EntityLink> {
  const { data } = await api.post<EntityLink>(
    `/v1/entities/${encodeURIComponent(sourceId)}/links`,
    body,
  )
  return data
}

/** The largest page `GET /entities/{id}/links` returns. */
export const LINK_PAGE_LIMIT = 1000

export interface EntityLinkQuery {
  direction: 'outgoing' | 'incoming'
  link_type?: string
  peer_id?: string
  /** `next_cursor` of the previous page. */
  cursor?: string | null
  /** 1 to 1000, default 100. */
  limit?: number
}

// Ordered by (link_type, other end); a link deleted meanwhile does not break a walk.
export async function fetchEntityLinks(
  entityId: string,
  params: EntityLinkQuery,
): Promise<PaginatedResult<EntityLink>> {
  const { data } = await api.get<PaginatedResult<EntityLink>>(
    `/v1/entities/${encodeURIComponent(entityId)}/links`,
    { params },
  )
  return data
}

export async function fetchAllEntityLinks(
  entityId: string,
  params: EntityLinkQuery,
): Promise<EntityLink[]> {
  const links: EntityLink[] = []
  let cursor: string | null = null
  do {
    const page = await fetchEntityLinks(entityId, { ...params, cursor, limit: LINK_PAGE_LIMIT })
    links.push(...page.items)
    cursor = page.next_cursor
  } while (cursor)
  return links
}

export async function fetchEntityLinkCounts(entityId: string): Promise<EntityLinkCounts> {
  const { data } = await api.get<EntityLinkCounts>(
    `/v1/entities/${encodeURIComponent(entityId)}/links/counts`,
  )
  return data
}

export async function deleteLink(sourceId: string, linkId: string): Promise<void> {
  await api.delete(
    `/v1/entities/${encodeURIComponent(sourceId)}/links/${encodeURIComponent(linkId)}`,
  )
}
