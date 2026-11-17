import { test, expect, type Page } from '@playwright/test'
import type { QueryNode } from '../../src/types/domain'
import { VIEW_PATH } from './fixtures/mock-backend'
import {
  directChildren,
  installFakeDataApi,
  sameWhere,
  type ApiCall,
  type FakeDataApi,
} from './fixtures/fake-data-api'

const treeRow = (page: Page, name: string) =>
  page.locator('.tree-node__row').filter({ hasText: name })
const allDatasets = (page: Page) => page.locator('.tree-node__row--root')
const cardIds = (page: Page) => page.locator('.content-layout__main .entity-id')
const banner = (page: Page) => page.locator('.entities-page > .v-alert')
const resultCount = (page: Page, count: number) =>
  page.getByText(`${count} entities in current query`)

const membersIndexOf = (parentId: string) => (call: ApiCall) =>
  call.path === '/entities/query/index' && sameWhere(call, directChildren(parentId))

// Retried: the first scroll can land while the list is still growing or the layout moves.
async function scrollGallery(page: Page, fraction: number) {
  const scroller = page.locator('.entity-virtual-scroll__scroller')
  await expect(async () => {
    const { off, range } = await scroller.evaluate((el, f) => {
      const range = el.scrollHeight - el.clientHeight
      const target = Math.min(el.scrollHeight * f, range)
      el.scrollTo(0, target)
      return { off: Math.abs(el.scrollTop - target), range }
    }, fraction)
    expect(off).toBeLessThan(2)
    // A list not rendered at full length yet would "reach" any target at 0.
    expect(fraction === 0 || range > 0).toBe(true)
  }).toPass({ timeout: 10_000 })
}

function addMembers(api: FakeDataApi, parentId: string, prefix: string, count: number) {
  for (let index = 0; index < count; index += 1) {
    const id = `${prefix}${String(index).padStart(3, '0')}`
    api.entity(id)
    api.link(parentId, id)
  }
}

test.describe('latest query wins', () => {
  test('shows the members of the dataset clicked last when an earlier answer arrives late', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('brain', 'Brain MR')
    api.entity('a1')
    api.entity('b1')
    api.link('lung', 'a1')
    api.link('brain', 'b1')
    await page.goto(VIEW_PATH)

    const lungMembers = api.hold(membersIndexOf('lung'))
    await treeRow(page, 'Lung CT').click()
    await expect.poll(lungMembers.held).toBeGreaterThan(0)
    await treeRow(page, 'Brain MR').click()
    await expect(cardIds(page)).toHaveText(['b1'])

    await lungMembers.release()
    await api.settled()
    await expect(cardIds(page)).toHaveText(['b1'])
  })

  test('does not show the error of a query that was superseded', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('brain', 'Brain MR')
    api.entity('b1')
    api.link('brain', 'b1')
    await page.goto(VIEW_PATH)

    const lungMembers = api.hold(membersIndexOf('lung'), { status: 500, detail: 'Query failed' })
    await treeRow(page, 'Lung CT').click()
    await expect.poll(lungMembers.held).toBeGreaterThan(0)
    await treeRow(page, 'Brain MR').click()
    await expect(cardIds(page)).toHaveText(['b1'])

    await lungMembers.release()
    await api.settled()
    await expect(banner(page)).toHaveCount(0)
  })

  test('drops a dataset query once All datasets is selected', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.entity('m1')
    api.link('lung', 'm1')
    // More than one page, so the unscoped list loads records while scrolling.
    for (let index = 0; index < 120; index += 1) api.entity(`e${String(index).padStart(3, '0')}`)
    await page.goto(VIEW_PATH)

    const lungMembers = api.hold(membersIndexOf('lung'))
    await treeRow(page, 'Lung CT').click()
    await expect.poll(lungMembers.held).toBeGreaterThan(0)
    await allDatasets(page).click()
    await lungMembers.release()
    await api.settled()

    await expect(resultCount(page, 122)).toBeVisible()
    await scrollGallery(page, 1)
    await expect(cardIds(page).filter({ hasText: 'e119' })).toBeVisible()
  })

  test('drops a refresh of the query once the query is cleared', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 120; index += 1) api.entity(`e${String(index).padStart(3, '0')}`)
    const datasets: QueryNode = { type: 'filter', field: 'metadata.dataset', op: 'has_key' }
    await page.goto(`${VIEW_PATH}?q=${encodeURIComponent(JSON.stringify(datasets))}&qa=1`)
    await expect(cardIds(page)).toHaveText(['lung'])
    await page.getByText('Filter', { exact: true }).click()
    const clearFilter = page.locator('button:has(.mdi-filter-off)')
    await expect(clearFilter).toBeEnabled()

    const refresh = api.hold(
      (call) => call.path === '/entities/query/index' && sameWhere(call, datasets),
    )
    await api.sendEvent({ resource: 'data_entity', action: 'updated', data: { id: 'e000' } })
    await expect.poll(refresh.held).toBeGreaterThan(0)
    await clearFilter.click()
    await refresh.release()
    await api.settled()

    await expect(resultCount(page, 121)).toBeVisible()
    await scrollGallery(page, 1)
    await expect(cardIds(page).filter({ hasText: 'e119' })).toBeVisible()
  })

  const latePages: [string, 'answer' | 'error'][] = [
    ['cursor paging', 'answer'],
    ['cursor paging', 'error'],
    ['full index', 'error'],
  ]
  for (const [mode, late] of latePages) {
    test(`ignores a late ${late} for the previous dataset's next page (${mode})`, async ({
      page,
    }) => {
      const api = await installFakeDataApi(page)
      api.indexStreaming = mode === 'full index'
      api.dataset('lung', 'Lung CT')
      api.dataset('brain', 'Brain MR')
      addMembers(api, 'lung', 'a', 101)
      api.entity('b1')
      api.link('brain', 'b1')
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()
      await expect(resultCount(page, 101)).toBeVisible()

      const lungPage2 = api.hold(
        (call) => call.path === '/entities/query' && call.body?.cursor === 'a099',
        late === 'error' ? { status: 500, detail: 'Page failed' } : undefined,
      )
      await scrollGallery(page, 1)
      await expect.poll(lungPage2.held).toBeGreaterThan(0)
      await treeRow(page, 'Brain MR').click()
      await expect(cardIds(page)).toHaveText(['b1'])

      await lungPage2.release()
      await api.settled()
      await expect(cardIds(page)).toHaveText(['b1'])
      await expect(banner(page)).toHaveCount(0)
    })
  }

  test('loads a page of the current dataset while the previous dataset still loads it', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('chest', 'Chest XR')
    api.entity('c0')
    api.link('chest', 'c0')
    addMembers(api, 'lung', 'm', 101)
    // Both datasets need the page after m099 for their last member, m100.
    for (let index = 0; index <= 100; index += 1)
      api.link('chest', `m${String(index).padStart(3, '0')}`)
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()
    await expect(resultCount(page, 101)).toBeVisible()

    const lungPage2 = api.hold(
      (call) =>
        call.path === '/entities/query' &&
        call.body?.cursor === 'm099' &&
        sameWhere(call, directChildren('lung')),
    )
    await scrollGallery(page, 1)
    await expect.poll(lungPage2.held).toBeGreaterThan(0)
    await scrollGallery(page, 0)
    await treeRow(page, 'Chest XR').click()
    await expect(cardIds(page).first()).toHaveText('c0')
    await expect(resultCount(page, 102)).toBeVisible()
    await scrollGallery(page, 1)

    await expect(cardIds(page).filter({ hasText: 'm100' })).toBeVisible()
    await lungPage2.release()
  })

  for (const late of ['answer', 'error'] as const) {
    test(`the add dialog ignores a late ${late} of its initial listing`, async ({ page }) => {
      const api = await installFakeDataApi(page)
      api.dataset('lung', 'Lung CT')
      api.dataset('brain', 'Brain MR')
      api.entity('x1')
      api.entity('x2')
      api.link('lung', 'x1')
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()

      const listing = api.hold(
        (call) => call.path === '/entities/query' && sameWhere(call, null),
        late === 'error' ? { status: 500, detail: 'Listing failed' } : undefined,
      )
      await page.getByRole('button', { name: 'Add entities' }).click()
      await expect.poll(listing.held).toBeGreaterThan(0)
      const dialog = page.getByRole('dialog')
      await dialog.getByRole('button', { name: 'Examples' }).click()
      await page.getByText('Entities not in any dataset').click()
      const results = dialog.locator('.add-entities__grid .entity-id')
      await expect(results).toHaveText(['lung', 'brain', 'x2'])

      await listing.release()
      await api.settled()
      await expect(results).toHaveText(['lung', 'brain', 'x2'])
      await expect(dialog.locator('.v-alert')).toHaveCount(0)
    })
  }

  test('the add dialog shows its spinner until the latest run answers', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.entity('x1')
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()

    const listing = api.hold((call) => call.path === '/entities/query' && sameWhere(call, null))
    await page.getByRole('button', { name: 'Add entities' }).click()
    await expect.poll(listing.held).toBe(1)
    const query = api.hold(
      (call) =>
        call.path === '/entities/query' &&
        JSON.stringify(call.body?.where).includes('no_incoming_link'),
    )
    const dialog = page.getByRole('dialog')
    await dialog.getByRole('button', { name: 'Examples' }).click()
    await page.getByText('Entities not in any dataset').click()
    await expect.poll(query.held).toBe(1)

    const answeredBefore = await api.answered()
    await listing.release()
    await expect.poll(api.answered).toBeGreaterThan(answeredBefore)
    await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 0)))
    const spinner = dialog.locator('.add-entities__body > .v-progress-linear')
    await expect(spinner).toBeVisible()

    await query.release()
    await expect(dialog.locator('.add-entities__grid .entity-id')).toHaveText(['lung', 'x1'])
    await expect(spinner).toBeHidden()
  })
})
