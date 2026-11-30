import type { Page } from '@playwright/test'
import type {
  EntityIndexSnapshot,
  MetadataFieldInfo,
  MetadataFieldListResponse,
  MetadataFieldValuesResponse,
  QueryResponse,
} from '../../../src/types/domain'

/** short_id of the project the shell has selected; served under its prefix like on the platform. */
export const PROJECT = 'c0ffee42'
export const VIEW_PATH = `/project/${PROJECT}/data-ui/`
/** The view outside the shell, without a selected project. */
export const STANDALONE_VIEW_PATH = '/data-ui/'

// Mock shapes are the app's own src/types/domain.ts types, so a contract
// change fails the type-check of this suite.
export interface MockData {
  metadataKeys: string[]
  /** Field hints per key. Like the server, only paths below the key, never the bare key. */
  metadataFields: Record<string, MetadataFieldInfo[]>
}

function fieldInfo(key: string, path: string, value_type: string): MetadataFieldInfo {
  return { key, path, field: `metadata.${key}.${path}`, value_type, source: 'schema+data' }
}

export function defaultMockData(): MockData {
  return {
    metadataKeys: ['dataset'],
    metadataFields: {
      dataset: [
        fieldInfo('dataset', 'name', 'string'),
        fieldInfo('dataset', 'flag', 'boolean'),
        fieldInfo('dataset', 'tags', 'array'),
      ],
    },
  }
}

const emptyIndex: EntityIndexSnapshot = { items: [], next_cursor: null, total_count: 0 }
const emptyQuery: QueryResponse = { results: [], next_cursor: null, total_count: 0 }

export async function seedShellState(page: Page) {
  await page.addInitScript(() => {
    localStorage.setItem('settings', JSON.stringify({ darkMode: false }))
  })
}

/** Intercept every data-api call of the view (an empty catalogue) so it boots without a platform. */
export async function installMockBackend(page: Page, data: MockData = defaultMockData()) {
  await seedShellState(page)
  // Specs that open the Storage tab install fake-storage-api.ts over this.
  await page.route('**/storage-api/**', (route) =>
    route.fulfill({ status: 501, json: { detail: 'storage-api not mocked' } }),
  )
  await page.routeWebSocket(/\/data-api\/v1\/ws\/events$/, () => {})
  await page.route('**/data-api/**', (route) => {
    const request = route.request()
    const method = request.method()
    const path = new URL(request.url()).pathname.replace(/^.*\/data-api\/v1/, '')

    if (method === 'GET' && path === '/entities/index/full')
      return route.fulfill({ json: emptyIndex })
    if (method === 'POST' && path === '/entities/query/index')
      return route.fulfill({ json: emptyIndex })
    if (method === 'POST' && path === '/entities/query') return route.fulfill({ json: emptyQuery })
    if (method === 'GET' && path === '/metadata/keys')
      return route.fulfill({ json: data.metadataKeys })

    const fields = path.match(/^\/metadata\/keys\/([^/]+)\/fields$/)
    if (method === 'GET' && fields) {
      const key = decodeURIComponent(fields[1]!)
      const body: MetadataFieldListResponse = {
        key,
        total_entries: 2,
        sampled_entries: 2,
        fields: data.metadataFields[key] ?? [],
      }
      return route.fulfill({ json: body })
    }

    const values = path.match(/^\/metadata\/keys\/([^/]+)\/field-values$/)
    if (method === 'GET' && values) {
      const key = decodeURIComponent(values[1]!)
      const valuePath = new URL(request.url()).searchParams.get('path') ?? ''
      const body: MetadataFieldValuesResponse = {
        key,
        path: valuePath,
        field: `metadata.${key}.${valuePath}`,
        values: [],
        sampled_entries: 0,
        matches: 0,
      }
      return route.fulfill({ json: body })
    }

    // Not 404: the store treats a 404 on the index endpoints as "fall back to
    // pagination", which would silently switch code paths.
    return route.fulfill({ status: 501, json: { detail: `Not mocked: ${method} ${path}` } })
  })
}
