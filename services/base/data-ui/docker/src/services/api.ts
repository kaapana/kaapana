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
} from '@/types/domain'
import type { StorageFile, StorageLocation } from '@/types/storage'
import { getProjectBase } from '@/services/projectBase'

const configuredBaseUrl = import.meta.env.VITE_API_BASE_URL?.trim()
// Under the project prefix the gateway sets the Project header, so data-api and storage-api narrow
// every call to the selected project and create into it.
export const DATA_API_BASE_URL = configuredBaseUrl
  ? `${getProjectBase()}${configuredBaseUrl}`
  : undefined

const api = axios.create({
  // Use configured base URL when provided, otherwise rely on same-origin relative paths via Vite proxy
  baseURL: DATA_API_BASE_URL,
})

// storage-api is served beside data-api on the platform origin.
const STORAGE_API_BASE_URL = `${getProjectBase()}/storage-api`

const storageApi = axios.create({ baseURL: STORAGE_API_BASE_URL })

// The backend's reason is in FastAPI's `detail` (a string, or a list of
// validation errors); without this every failure reads "Request failed with
// status code 4xx".
async function detailAsMessage(error: unknown) {
  if (isAxiosError(error)) {
    let data: unknown = error.response?.data
    // A blob request (a file preview) gets its error body as a Blob too.
    if (data instanceof Blob) {
      data = await data
        .text()
        .then((text) => JSON.parse(text) as unknown)
        .catch(() => undefined)
    }
    const detail = (data as { detail?: unknown } | null | undefined)?.detail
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
}

api.interceptors.response.use(undefined, detailAsMessage)
storageApi.interceptors.response.use(undefined, detailAsMessage)

function buildAbsoluteUrl(path: string, base = DATA_API_BASE_URL): string {
  const configuredBase = base?.trim()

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
  metadata: MetadataEntry[]
}): Promise<DataEntity> {
  // POST /entities only creates: an id that exists already answers 409.
  const body = {
    id: payload.id,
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

function storageLocationPath(entityId: string, locationId: string): string {
  return `/v1/entities/${encodeURIComponent(entityId)}/locations/${encodeURIComponent(locationId)}`
}

function storageFilePath(entityId: string, locationId: string, path: string): string {
  const segments = path.split('/').map(encodeURIComponent).join('/')
  return `${storageLocationPath(entityId, locationId)}/files/${segments}`
}

// The platform may answer a path with an HTML page instead of the API's JSON.
function asList<T>(data: unknown): T[] {
  if (!Array.isArray(data)) {
    throw new Error('storage-api did not answer with a list')
  }
  return data as T[]
}

export async function fetchStorageLocations(entityId: string): Promise<StorageLocation[]> {
  const { data } = await storageApi.get<unknown>(
    `/v1/entities/${encodeURIComponent(entityId)}/locations`,
  )
  return asList<StorageLocation>(data)
}

export async function fetchStorageFiles(
  entityId: string,
  locationId: string,
): Promise<StorageFile[]> {
  const { data } = await storageApi.get<unknown>(
    `${storageLocationPath(entityId, locationId)}/files`,
  )
  return asList<StorageFile>(data)
}

export async function fetchStorageFileBlob(
  entityId: string,
  locationId: string,
  path: string,
): Promise<Blob> {
  const { data } = await storageApi.get<Blob>(storageFilePath(entityId, locationId, path), {
    responseType: 'blob',
  })
  return data
}

export function buildStorageFileUrl(entityId: string, locationId: string, path: string): string {
  return buildAbsoluteUrl(storageFilePath(entityId, locationId, path), STORAGE_API_BASE_URL)
}

export function buildStorageLocationDownloadUrl(entityId: string, locationId: string): string {
  return buildAbsoluteUrl(
    `${storageLocationPath(entityId, locationId)}/download`,
    STORAGE_API_BASE_URL,
  )
}
