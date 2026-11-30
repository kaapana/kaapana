import { test, expect, type Page } from '@playwright/test'
import { PROJECT, STANDALONE_VIEW_PATH, VIEW_PATH } from './fixtures/mock-backend'
import { installFakeDataApi } from './fixtures/fake-data-api'
import { installFakeStorageApi } from './fixtures/fake-storage-api'

// The shell serves the view under /project/<short_id>/; only under that prefix does the gateway
// set the Project header that narrows data-api and storage-api to the selected project.
const PREFIX = `/project/${PROJECT}`
const ENTITY = 'e1'
const ARTIFACT_PATH = `/data-api/v1/entities/${ENTITY}/metadata/scan/artifacts/a1`
const LOCATION_PATH = `/storage-api/v1/entities/${ENTITY}/locations/loc`
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64',
)

const detailDialog = (page: Page) =>
  page.getByRole('dialog').filter({ has: page.getByRole('tab', { name: 'Storage' }) })

async function openView(page: Page, path: string) {
  const data = await installFakeDataApi(page)
  data.entity(ENTITY, 'a1')
  await installFakeStorageApi(page, {
    [ENTITY]: [
      {
        id: 'loc',
        store: 'minio',
        type: 's3',
        download_precedence: 0,
        created_at: '2026-11-30T10:00:00Z',
        locator: { key: `p/${ENTITY}/`, is_prefix: true },
        files: [{ path: 'notes.txt', size: 3, body: 'abc' }],
      },
    ],
  })
  await page.route(
    /\/data-api\/v1\/entities\/[^/]+\/metadata\/[^/]+\/artifacts\/[^/?]+(\?|$)/,
    (route) => route.fulfill({ contentType: 'image/png', body: PNG }),
  )
  // Matched anywhere in the path, so a call that skips the prefix is caught too.
  const requests: string[] = []
  page.on('request', (request) => {
    const { pathname } = new URL(request.url())
    if (/\/(data-api|storage-api)\//.test(pathname)) requests.push(pathname)
  })
  await page.goto(path)
  return { data, requests }
}

/** Opens every place the view hands a data-api or storage-api URL to the browser or calls one. */
async function exerciseView(page: Page, base: string) {
  const origin = new URL(page.url()).origin
  const card = page
    .locator('.entity-card')
    .filter({ has: page.locator('.entity-id', { hasText: ENTITY }) })
  await expect(card.locator('img')).toHaveAttribute('src', `${origin}${base}${ARTIFACT_PATH}`)

  await card.getByRole('button', { name: 'View details' }).click()
  const detail = detailDialog(page)
  await detail.getByRole('tab', { name: 'Storage' }).click()
  await expect(detail.getByRole('link', { name: 'Download location' })).toHaveAttribute(
    'href',
    `${origin}${base}${LOCATION_PATH}/download`,
  )
  await expect(detail.getByRole('link', { name: 'Download', exact: true })).toHaveAttribute(
    'href',
    `${origin}${base}${LOCATION_PATH}/files/notes.txt`,
  )
  await expect(detail.locator('.file-preview')).toHaveText('abc')

  await detail.getByRole('tab', { name: 'Artifacts' }).click()
  const artifacts = detail.locator('.artifact-table')
  await expect(artifacts.getByRole('link', { name: 'Download' })).toHaveAttribute(
    'href',
    `${origin}${base}${ARTIFACT_PATH}`,
  )
  await artifacts.getByRole('button', { name: 'Preview' }).click()
  await expect(page.locator('iframe.preview-frame')).toHaveAttribute(
    'src',
    `${origin}${base}${ARTIFACT_PATH}?disposition=inline`,
  )
}

test.describe('project scope', () => {
  test('calls, links and the event socket carry the prefix of the project in the document URL', async ({
    page,
  }) => {
    const { data, requests } = await openView(page, VIEW_PATH)

    await exerciseView(page, PREFIX)

    await expect
      .poll(() => new URL(data.socketUrl()).pathname)
      .toBe(`${PREFIX}/data-api/v1/ws/events`)
    await data.settled()
    expect(requests).toEqual(expect.arrayContaining([`${PREFIX}${LOCATION_PATH}/files/notes.txt`]))
    expect(requests.filter((path) => !path.startsWith(`${PREFIX}/`))).toEqual([])
  })

  test('creates a dataset in the selected project', async ({ page }) => {
    const { data } = await openView(page, VIEW_PATH)
    // data-api takes the project of a create from the Project header; without one it answers 400.
    await page.route(/\/data-api\/v1\/entities$/, (route) => {
      const request = route.request()
      if (request.method() !== 'POST') return route.fallback()
      if (!new URL(request.url()).pathname.startsWith(`${PREFIX}/`)) {
        return route.fulfill({ status: 400, json: { detail: 'Name the project of the entity' } })
      }
      const body = request.postDataJSON() as { id: string; metadata: { data: { name: string } }[] }
      data.dataset(body.id, body.metadata[0]!.data.name)
      return route.fulfill({ json: body })
    })

    await page.locator('button:has(.mdi-folder-plus-outline)').click()
    const dialog = page.getByRole('dialog').filter({ hasText: 'Create dataset' })
    await dialog.getByLabel('Dataset name').fill('Lung CT')
    await dialog.getByRole('button', { name: 'Create' }).click()

    await expect(dialog).toBeHidden()
    await expect(page.locator('.tree-node__row').filter({ hasText: 'Lung CT' })).toBeVisible()
  })

  test('served without a project, the view calls and links both APIs unprefixed', async ({
    page,
  }) => {
    const { data, requests } = await openView(page, STANDALONE_VIEW_PATH)

    await exerciseView(page, '')

    await expect.poll(() => new URL(data.socketUrl()).pathname).toBe('/data-api/v1/ws/events')
    await data.settled()
    expect(requests).toEqual(expect.arrayContaining([`${LOCATION_PATH}/files/notes.txt`]))
    expect(requests.filter((path) => !/^\/(data-api|storage-api)\//.test(path))).toEqual([])
  })
})
