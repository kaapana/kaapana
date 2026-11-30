import { test, expect, type Page } from '@playwright/test'
import { PROJECT, VIEW_PATH } from './fixtures/mock-backend'
import { installFakeDataApi } from './fixtures/fake-data-api'
import { installFakeStorageApi, type FakeLocation } from './fixtures/fake-storage-api'

const ENTITY = 'e1'
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64',
)
const MiB = 1024 * 1024

function s3Location(id: string, overrides: Partial<FakeLocation> = {}): FakeLocation {
  return {
    id,
    store: 'minio',
    type: 's3',
    download_precedence: 0,
    created_at: '2026-11-28T10:00:00Z',
    locator: { key: `p/${ENTITY}/`, is_prefix: true },
    files: [],
    ...overrides,
  }
}

const pacsLocation = (id: string, overrides: Partial<FakeLocation> = {}): FakeLocation =>
  s3Location(id, {
    store: 'dcm4chee',
    type: 'pacs',
    locator: { study_uid: '1.2', series_uid: '1.2.3' },
    ...overrides,
  })

async function openStorageTab(page: Page, locations: FakeLocation[]) {
  const data = await installFakeDataApi(page)
  data.entity(ENTITY)
  const storage = await installFakeStorageApi(page, { [ENTITY]: locations })
  await page.goto(VIEW_PATH)
  await page
    .locator('.entity-card')
    .filter({ has: page.locator('.entity-id', { hasText: ENTITY }) })
    .getByRole('button', { name: 'View details' })
    .click()
  const detail = page.getByRole('dialog')
  await detail.getByRole('tab', { name: 'Storage' }).click()
  return { detail, storage }
}

const rows = (page: Page) => page.getByRole('dialog').locator('.location-row')
const treeItem = (page: Page, name: string) =>
  page.getByRole('dialog').locator('.v-treeview-item').filter({ hasText: name })
const filePreview = (page: Page) => page.getByRole('dialog').locator('.file-preview')
const fileReads = (requests: string[]) => requests.filter((path) => /\/files\/./.test(path))

test.describe('storage tab', () => {
  test('lists the locations in storage-api order and marks every one of the top precedence', async ({
    page,
  }) => {
    await openStorageTab(page, [
      s3Location('archive', {
        store: 'archive',
        download_precedence: 10,
        locator: { key: 'a/e1/report.pdf' },
      }),
      pacsLocation('series', { download_precedence: 10 }),
      s3Location('minio'),
    ])

    await expect(rows(page).locator('.location-row__store')).toHaveText([
      'archive',
      'dcm4chee',
      'minio',
    ])
    await expect(rows(page).locator('.location-row__locator')).toHaveText([
      'a/e1/report.pdf',
      'Study 1.2 · Series 1.2.3',
      'p/e1/',
    ])
    const chips = [
      ['s3', 'precedence 10', 'Serves downloads'],
      ['pacs', 'precedence 10', 'Serves downloads'],
      ['s3', 'precedence 0'],
    ]
    for (const [index, texts] of chips.entries()) {
      await expect(rows(page).nth(index).locator('.v-chip')).toHaveText(texts)
    }
    await expect(page.getByRole('dialog').getByRole('alert')).toHaveCount(0)
  })

  test('warns that downloads fail while a location is in a store no longer configured', async ({
    page,
  }) => {
    await openStorageTab(page, [
      s3Location('archive', { store: 'archive', download_precedence: 10 }),
      s3Location('retired', {
        store: 'old-nas',
        type: null,
        download_precedence: null,
        locator: { key: 'x' },
      }),
    ])

    await expect(
      page.getByText("A location's store is not configured; downloads of this entity fail."),
    ).toBeVisible()
    await expect(rows(page).nth(1).locator('.location-row__locator')).toHaveText('key: x')
    await expect(rows(page).nth(0).locator('.v-chip')).toHaveText(['s3', 'precedence 10'])
    await expect(rows(page).nth(1).locator('.v-chip')).toHaveText([
      'store not configured',
      'precedence —',
    ])
  })

  test('links each location and the selected file to their downloads', async ({ page }) => {
    const name = 'sub dir/ü #1.bin'
    await openStorageTab(page, [
      s3Location('loc-a', { files: [{ path: name, size: 3, body: 'abc' }] }),
      s3Location('loc/b'),
    ])
    const origin = new URL(page.url()).origin
    const base = `${origin}/project/${PROJECT}/storage-api/v1/entities/${ENTITY}/locations`

    const links = rows(page).getByRole('link', { name: 'Download location' })
    await expect(links.nth(0)).toHaveAttribute('href', `${base}/loc-a/download`)
    await expect(links.nth(1)).toHaveAttribute('href', `${base}/loc%2Fb/download`)
    await expect(
      page.getByRole('dialog').getByRole('link', { name: 'Download', exact: true }),
    ).toHaveAttribute('href', `${base}/loc-a/files/sub%20dir/%C3%BC%20%231.bin`)
  })

  test('shows the first location by default as a tree of its files with their sizes', async ({
    page,
  }) => {
    const { storage } = await openStorageTab(page, [
      s3Location('first', {
        files: [
          { path: 'a.json', size: 2 },
          { path: 'sub/b.bin', size: 3 * 1024 },
          { path: 'sub/deeper/c.txt', size: 4 },
        ],
      }),
      s3Location('second', {
        files: [
          { path: 'x.bin', size: 1 },
          { path: 'y.bin', size: 1 },
        ],
      }),
    ])

    await expect(treeItem(page, 'a.json')).toContainText('2.0 B')
    await expect(treeItem(page, 'b.bin')).toBeHidden()
    await treeItem(page, 'sub').click()
    await expect(treeItem(page, 'b.bin')).toContainText('3.0 KB')
    await expect(treeItem(page, 'deeper')).toBeVisible()
    await expect(page.getByRole('dialog').getByText('Select a file to see it.')).toBeVisible()

    await rows(page).nth(1).click()
    await expect(treeItem(page, 'x.bin')).toBeVisible()
    await expect(treeItem(page, 'a.json')).toHaveCount(0)
    expect(storage.requests).toEqual([
      `/entities/${ENTITY}/locations`,
      `/entities/${ENTITY}/locations/first/files`,
      `/entities/${ENTITY}/locations/second/files`,
    ])
  })

  test('shows the only file of a location directly, a JSON file pretty-printed', async ({
    page,
  }) => {
    await openStorageTab(page, [
      s3Location('one', { files: [{ path: 'meta.json', size: 15, body: '{"a":1,"b":[2]}' }] }),
    ])

    await expect(page.getByRole('dialog').locator('.file-tree')).toHaveCount(0)
    await expect(page.getByRole('dialog').locator('.file-detail__name')).toHaveText('meta.json')
    await expect(filePreview(page)).toHaveJSProperty(
      'textContent',
      JSON.stringify({ a: 1, b: [2] }, null, 2),
    )
  })

  test('previews a text file as text, never as markup', async ({ page }) => {
    const text = '<b id="injected">bold</b>\nline 2'
    await openStorageTab(page, [
      s3Location('loc', {
        files: [
          { path: 'notes.txt', size: text.length, body: text },
          { path: 'broken.json', size: 5, body: '{"a":' },
        ],
      }),
    ])

    await treeItem(page, 'notes.txt').click()
    await expect(filePreview(page)).toHaveJSProperty('textContent', text)
    await expect(page.locator('#injected')).toHaveCount(0)

    await treeItem(page, 'broken.json').click()
    await expect(filePreview(page)).toHaveJSProperty('textContent', '{"a":')
  })

  test('previews an image sent as an octet-stream through an object URL', async ({ page }) => {
    await openStorageTab(page, [
      s3Location('loc', {
        files: [
          { path: 'scan.PNG', size: PNG.length, body: PNG },
          { path: 'other.txt', size: 1, body: 'x' },
        ],
      }),
    ])

    await treeItem(page, 'scan.PNG').click()
    const image = page.getByRole('dialog').getByRole('img', { name: 'scan.PNG' })
    await expect(image).toHaveAttribute('src', /^blob:/)
    await expect.poll(() => image.evaluate((img: HTMLImageElement) => img.naturalWidth)).toBe(1)
  })

  test('offers a file over 1 MiB only for download, without fetching it', async ({ page }) => {
    const { storage } = await openStorageTab(page, [
      s3Location('loc', {
        files: [
          { path: 'big.txt', size: MiB + 1 },
          { path: 'small.txt', size: 1, body: 'x' },
        ],
      }),
    ])

    await treeItem(page, 'big.txt').click()
    await expect(page.getByRole('dialog').locator('.file-detail__name')).toHaveText('big.txt')
    await expect(page.getByRole('dialog').getByText('No preview:')).toBeVisible()
    await expect(
      page.getByRole('dialog').getByRole('link', { name: 'Download', exact: true }),
    ).toBeVisible()
    await page.waitForTimeout(300)
    expect(fileReads(storage.requests)).toEqual([])
  })

  test('offers a DICOM file only for download, without fetching it', async ({ page }) => {
    const { storage } = await openStorageTab(page, [
      s3Location('loc', {
        files: [
          { path: 'image.dcm', size: 10 },
          { path: 'page.html', size: 10 },
        ],
      }),
    ])

    for (const name of ['image.dcm', 'page.html']) {
      await treeItem(page, name).click()
      await expect(page.getByRole('dialog').locator('.file-detail__name')).toHaveText(name)
      await expect(page.getByRole('dialog').getByText('No preview:')).toBeVisible()
    }
    await page.waitForTimeout(300)
    expect(fileReads(storage.requests)).toEqual([])
  })

  test('lists the instances of a PACS location without sizes and fetches none', async ({
    page,
  }) => {
    const { storage } = await openStorageTab(page, [
      pacsLocation('series', {
        files: [
          { path: '1.2.3.1.dcm', size: null },
          { path: '1.2.3.2.dcm', size: null },
        ],
      }),
    ])

    await expect(treeItem(page, '1.2.3.1.dcm')).toContainText('—')
    await treeItem(page, '1.2.3.2.dcm').click()
    await expect(page.getByRole('dialog').locator('.file-detail')).toContainText('1.2.3.2.dcm · —')
    await expect(page.getByRole('dialog').getByText('No preview:')).toBeVisible()
    await page.waitForTimeout(300)
    expect(fileReads(storage.requests)).toEqual([])
  })

  test('shows a file whose name storage-api will not serve without a link or a preview', async ({
    page,
  }) => {
    const unsafe = '../sign_out.json'
    const { storage } = await openStorageTab(page, [
      s3Location('one', { files: [{ path: unsafe, size: 2, readable: false, body: '{}' }] }),
      s3Location('two', {
        files: [
          { path: unsafe, size: 2, readable: false, body: '{}' },
          { path: 'ok.txt', size: 1, body: 'x' },
        ],
      }),
    ])
    const detail = page.getByRole('dialog')
    const hint = detail.getByText("This file's name is not a safe path, so it can't be served.")

    await expect(hint).toBeVisible()
    await rows(page).nth(1).click()
    await treeItem(page, '..').click()
    await treeItem(page, 'sign_out.json').click()
    await expect(detail.locator('.file-detail__name')).toHaveText('sign_out.json')
    await expect(hint).toBeVisible()

    await expect(detail.locator('.file-detail a, .file-preview')).toHaveCount(0)
    await expect(detail.locator('a[href*="sign_out"]')).toHaveCount(0)
    await page.waitForTimeout(300)
    expect(fileReads(storage.requests)).toEqual([])
  })

  test('shows why a preview failed in storage-api words', async ({ page }) => {
    await openStorageTab(page, [
      s3Location('loc', {
        files: [
          { path: 'gone.json', size: 2 },
          { path: 'other.txt', size: 1 },
        ],
      }),
    ])
    await page.route('**/storage-api/**/files/gone.json', (route) =>
      route.fulfill({ status: 404, json: { detail: 'The specified key does not exist.' } }),
    )

    await treeItem(page, 'gone.json').click()

    await expect(
      page
        .getByRole('dialog')
        .getByText('Could not load the preview: The specified key does not exist.'),
    ).toBeVisible()
  })

  for (const [failure, answer, message] of [
    ['an error', { status: 502, json: { detail: 'Data API unreachable' } }, 'Data API unreachable'],
    [
      'a page instead of the API',
      { status: 200, contentType: 'text/html', body: '<!doctype html><title>Kaapana</title>' },
      'storage-api did not answer with a list',
    ],
  ] as const) {
    test(`shows ${failure} of storage-api in the tab and keeps the dialog working`, async ({
      page,
    }) => {
      const data = await installFakeDataApi(page)
      data.entity(ENTITY)
      await page.route('**/storage-api/**', (route) => route.fulfill(answer))
      await page.goto(VIEW_PATH)
      await page.locator('.entity-card').getByRole('button', { name: 'View details' }).click()
      const detail = page.getByRole('dialog')
      await detail.getByRole('tab', { name: 'Storage' }).click()

      await expect(
        detail.getByText(`Could not load the storage locations: ${message}`),
      ).toBeVisible()
      await detail.getByRole('tab', { name: /Links/ }).click()
      await expect(detail.getByText('No outgoing links yet.')).toBeVisible()
    })
  }

  test('says why a 403 of storage-api hides the files instead of showing an error', async ({
    page,
  }) => {
    const data = await installFakeDataApi(page)
    data.entity(ENTITY)
    await page.route('**/storage-api/**', (route) =>
      route.fulfill({ status: 403, json: { detail: 'DATA_READ is not granted in project p' } }),
    )
    await page.goto(VIEW_PATH)
    await page.locator('.entity-card').getByRole('button', { name: 'View details' }).click()
    const detail = page.getByRole('dialog')
    await detail.getByRole('tab', { name: 'Storage' }).click()

    await expect(
      detail.getByText(
        'You can see this entity but not its files: that needs the data read right in its project.',
      ),
    ).toBeVisible()
    await expect(detail.getByText(/Could not load/)).toHaveCount(0)
  })

  test('shows that no locations are recorded', async ({ page }) => {
    await openStorageTab(page, [])

    await expect(page.getByRole('dialog').getByText('No locations recorded')).toBeVisible()
    await expect(rows(page)).toHaveCount(0)
  })
})
