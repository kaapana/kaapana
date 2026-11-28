import type { Page } from '@playwright/test'
import type { StorageFile, StorageLocation } from '../../../src/types/storage'

export interface FakeFile extends Omit<StorageFile, 'readable'> {
  /** Listed as storage-api lists it; true when left out. */
  readable?: boolean
  /** The file's bytes; empty when left out. */
  body?: string | Buffer
}

export interface FakeLocation extends StorageLocation {
  files: FakeFile[]
}

/**
 * In-memory storage-api for the Storage tab: each entity's locations in the order given, their
 * files, and the files' bytes, sent as storage-api sends them (an octet-stream attachment).
 */
export async function installFakeStorageApi(page: Page, locations: Record<string, FakeLocation[]>) {
  /** Path below `/storage-api/v1` of every request, in arrival order. */
  const requests: string[] = []
  const find = (entityId: string, locationId: string) =>
    (locations[entityId] ?? []).find((location) => location.id === locationId)

  await page.route('**/storage-api/**', (route) => {
    const path = new URL(route.request().url()).pathname.replace(/^.*\/storage-api\/v1/, '')
    requests.push(path)
    const [, entityId, locationId, rest] =
      path.match(/^\/entities\/([^/]+)\/locations(?:\/([^/]+)\/(files(?:\/.*)?))?$/) ?? []
    if (entityId === undefined) {
      return route.fulfill({ status: 501, json: { detail: `Not mocked: ${path}` } })
    }
    if (locationId === undefined) {
      const listed: StorageLocation[] = (locations[decodeURIComponent(entityId)] ?? []).map(
        ({ files: _files, ...location }) => location,
      )
      return route.fulfill({ json: listed })
    }
    const location = find(decodeURIComponent(entityId), decodeURIComponent(locationId))
    if (!location) {
      return route.fulfill({ status: 404, json: { detail: `Location ${locationId} not found` } })
    }
    if (rest === 'files') {
      const listed: StorageFile[] = location.files.map(({ path: filePath, size, readable }) => ({
        path: filePath,
        size,
        readable: readable ?? true,
      }))
      return route.fulfill({ json: listed })
    }
    const filePath = rest!.slice('files/'.length).split('/').map(decodeURIComponent).join('/')
    const file = location.files.find((candidate) => candidate.path === filePath)
    if (!file) {
      return route.fulfill({
        status: 404,
        json: { detail: `No file '${filePath}' in this location` },
      })
    }
    return route.fulfill({
      body: file.body ?? '',
      headers: {
        'content-type': 'application/octet-stream',
        'content-disposition': 'attachment',
        'x-content-type-options': 'nosniff',
      },
    })
  })
  return { requests }
}
