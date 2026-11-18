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

const rootNames = (page: Page) =>
  page.locator('.entity-tree__list > .tree-node > .tree-node__row .tree-node__name')
const childNames = (page: Page, parent: string) =>
  page
    .locator('.entity-tree__list > .tree-node')
    .filter({ hasText: parent })
    .locator('.tree-node .tree-node__name')
const treeRow = (page: Page, name: string) =>
  page.locator('.tree-node__row').filter({ hasText: name })
const allDatasets = (page: Page) => page.locator('.tree-node__row--root')
const cardIds = (page: Page) => page.locator('.content-layout__main .entity-id')
const resultCount = (page: Page, count: number) =>
  page.getByText(`${count} entities in current query`)

const isRootsReload = (call: ApiCall) =>
  call.path === '/entities/query/index' &&
  JSON.stringify(call.body?.where).includes('no_incoming_link')
const childDatasets = (parentId: string): QueryNode => ({
  type: 'group',
  op: 'and',
  children: [
    directChildren(parentId),
    { type: 'filter', field: 'metadata.dataset', op: 'has_key' },
  ],
})
const memberId = (index: number) => `m${String(index).padStart(3, '0')}`
const banner = (page: Page) => page.locator('.entities-page > .v-alert')
const isMembersIndex = (parentId: string) => (call: ApiCall) =>
  call.path === '/entities/query/index' && sameWhere(call, directChildren(parentId))
const isMemberCount = (id: string) => (call: ApiCall) =>
  call.path === '/entities/query' && call.body?.limit === 1 && sameWhere(call, directChildren(id))
const isPageAfter = (id: string) => (call: ApiCall) =>
  call.path === '/entities/query' && call.body?.cursor === id

function deletedEvent(id: string) {
  return { resource: 'data_entity' as const, action: 'deleted' as const, data: { id } }
}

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

// Walks down through loaded rows until the row holding `id` is rendered, then scrolls so the
// next row fills the rest of the view: that row is then the only one asking for data.
async function scrollToRowAfter(page: Page, id: string) {
  const reached = await page
    .locator('.entity-virtual-scroll__scroller')
    .evaluate(async (el, target) => {
      // Rows are re-measured and re-rendered while scrolling, so look them up every time.
      const offset = () => {
        const rows = [...el.querySelectorAll('.entity-row')]
        const index = rows.findIndex((row) =>
          [...row.querySelectorAll('.entity-id')].some((n) => n.textContent?.trim() === target),
        )
        const next = rows[index + 1]
        if (index < 0 || !next) return null
        const top = el.getBoundingClientRect().top
        const want = Math.max(10, el.clientHeight - next.getBoundingClientRect().height + 10)
        return rows[index]!.getBoundingClientRect().bottom - top - want
      }
      for (let step = 0; step < 300; step += 1) {
        const off = offset()
        if (off !== null && Math.abs(off) < 2) return true
        el.scrollBy(0, off ?? el.clientHeight)
        await new Promise((resolve) => setTimeout(resolve, 50))
      }
      return false
    }, id)
  expect(reached).toBe(true)
}

// Advances the paused clock through two periodic syncs (30 s each), letting the gallery
// ask for its rows and every answer land along the way.
async function passTwoSyncs(page: Page, api: FakeDataApi) {
  for (let step = 0; step < 120; step += 1) {
    await page.clock.runFor(500)
    await api.settled()
  }
}

async function seedMembers(api: FakeDataApi, count: number) {
  api.dataset('lung', 'Lung CT')
  for (let index = 0; index < count; index += 1) {
    api.entity(memberId(index))
    api.link('lung', memberId(index))
  }
}

test.describe('dataset tree', () => {
  test('shows the chevron of an unexpanded folder with nested datasets without loading links', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('brain', 'Brain MR')
    api.dataset('chest', 'Chest XR')
    api.link('lung', 'brain')
    await page.goto(VIEW_PATH)

    await expect(treeRow(page, 'Lung CT').locator('.tree-node__chevron')).toBeVisible()
    await api.settled()
    await expect(treeRow(page, 'Chest XR').locator('.tree-node__chevron')).toBeHidden()
    expect(api.calls.filter((call) => call.path.includes('/links'))).toEqual([])
  })

  test('shows the chevron of a folder whose member count failed until a reload counts it', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('brain', 'Brain MR')
    api.dataset('chest', 'Chest XR')
    api.entity('scan')
    api.link('lung', 'brain')
    const counting = api.fail(isMemberCount('chest'), { status: 500, detail: 'Count failed' })
    await page.goto(VIEW_PATH)
    await api.settled()

    // Without its count the tree cannot tell whether Chest XR holds datasets.
    await expect(treeRow(page, 'Chest XR').locator('.tree-node__chevron')).toBeVisible()
    await expect(treeRow(page, 'Chest XR').locator('.v-chip')).toHaveCount(0)

    await counting.release()
    await api.sendEvent(api.linkEvent('created', api.link('lung', 'scan')))
    await expect(treeRow(page, 'Chest XR').locator('.v-chip')).toHaveText('0')
    await expect(treeRow(page, 'Chest XR').locator('.tree-node__chevron')).toBeHidden()
  })

  test('keeps the tree filled while it reloads after link events', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('brain', 'Brain MR')
    api.dataset('chest', 'Chest XR')
    api.entity('study')
    api.entity('series')
    api.link('lung', 'brain')
    await page.goto(VIEW_PATH)
    await expect(rootNames(page)).toHaveText(['Lung CT', 'Chest XR'])
    await treeRow(page, 'Lung CT').locator('.tree-node__chevron').click()
    await expect(childNames(page, 'Lung CT')).toHaveText(['Brain MR'])

    const rootsReload = api.hold(isRootsReload)
    await api.sendEvent(api.linkEvent('created', api.link('lung', 'chest')))
    await api.sendEvent(api.linkEvent('created', api.link('study', 'series')))
    await expect.poll(rootsReload.held).toBeGreaterThan(0)
    await expect(rootNames(page)).toHaveText(['Lung CT', 'Chest XR'])
    await expect(page.getByText('Loading datasets…')).toHaveCount(0)
    await rootsReload.release()
    await expect(rootNames(page)).toHaveText(['Lung CT'])
    await expect(childNames(page, 'Lung CT')).toHaveText(['Brain MR', 'Chest XR'])

    await api.sendEvent(api.linkEvent('deleted', api.unlink('lung', 'brain')))
    await expect(rootNames(page)).toHaveText(['Lung CT', 'Brain MR'])
    await expect(childNames(page, 'Lung CT')).toHaveText(['Chest XR'])
    await api.settled()
    // A parent the tree does not show is not queried.
    const studyQueries = api.calls.filter(
      (call) => call.method === 'POST' && JSON.stringify(call.body?.where).includes('"study"'),
    )
    expect(studyQueries).toHaveLength(0)
  })

  test('reloads the tree once for a burst of link events', async ({ page }) => {
    await page.clock.install()
    const api = await installFakeDataApi(page)
    await seedMembers(api, 0)
    for (const id of ['a', 'b', 'c', 'd', 'e']) api.entity(id)
    await page.goto(VIEW_PATH)
    await expect(rootNames(page)).toHaveText(['Lung CT'])
    await page.clock.pauseAt(Date.now() + 1000)
    await api.settled()
    const reloads = () => api.calls.filter(isRootsReload).length
    const before = reloads()
    const handledBefore = await api.handled()

    for (const [index, id] of ['a', 'b', 'c'].entries()) {
      await api.sendEvent(api.linkEvent('created', api.link('lung', id)))
      await expect.poll(api.handled).toBe(handledBefore + index + 1)
    }
    await api.settled()
    expect(reloads()).toBe(before)
    await page.clock.runFor(400)
    await expect.poll(reloads).toBe(before + 1)
    await api.settled()
    expect(reloads()).toBe(before + 1)

    // A later burst, after the first one's 2 s cap has passed, waits for its own quiet gap.
    await page.clock.runFor(2000)
    for (const [index, id] of ['d', 'e'].entries()) {
      await api.sendEvent(api.linkEvent('created', api.link('lung', id)))
      await expect.poll(api.handled).toBe(handledBefore + 4 + index)
    }
    await page.clock.runFor(1)
    await api.settled()
    expect(reloads()).toBe(before + 1)
    await page.clock.runFor(399)
    await expect.poll(reloads).toBe(before + 2)
  })

  test('reloads the tree within 2 s while link events keep coming', async ({ page }) => {
    await page.clock.install()
    const api = await installFakeDataApi(page)
    await seedMembers(api, 0)
    for (let index = 0; index < 10; index += 1) api.entity(`s${index}`)
    await page.goto(VIEW_PATH)
    await expect(rootNames(page)).toHaveText(['Lung CT'])
    await page.clock.pauseAt(Date.now() + 1000)
    await api.settled()
    const reloads = () => api.calls.filter(isRootsReload).length
    const before = reloads()
    const handledBefore = await api.handled()

    // One event every 200 ms, never the 400 ms gap the debounce waits for.
    for (let index = 0; index < 10; index += 1) {
      await api.sendEvent(api.linkEvent('created', api.link('lung', `s${index}`)))
      await expect.poll(api.handled).toBe(handledBefore + index + 1)
      expect(reloads()).toBe(before)
      await page.clock.runFor(200)
    }

    await expect.poll(reloads).toBe(before + 1)
  })

  test('keeps the tree filled after links are added and removed in the Links tab', async ({
    page,
  }) => {
    // Socket down: only the Links tab's own reload can refresh the tree.
    const api = await installFakeDataApi(page, { echo: false })
    api.dataset('lung', 'Lung CT')
    api.dataset('brain', 'Brain MR')
    await page.goto(VIEW_PATH)
    await expect(rootNames(page)).toHaveText(['Lung CT', 'Brain MR'])
    await page
      .locator('.entity-card')
      .filter({ hasText: 'lung' })
      .getByRole('button', { name: 'View details' })
      .click()
    const detail = page.getByRole('dialog')
    await detail.getByRole('tab', { name: /Links/ }).click()

    await detail.getByRole('button', { name: 'Add child (contains)' }).click()
    await detail.getByLabel('Target entity UUID').fill('brain')
    await detail.getByRole('button', { name: 'Add link' }).click()
    await expect(rootNames(page)).toHaveText(['Lung CT'])

    await detail
      .locator('.link-row')
      .filter({ hasText: 'brain' })
      .locator('button:has(.mdi-delete)')
      .click()
    await expect(rootNames(page)).toHaveText(['Lung CT', 'Brain MR'])
  })

  test('reloads a folder whose expand was in flight when a link event arrived', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('brain', 'Brain MR')
    api.dataset('chest', 'Chest XR')
    api.link('lung', 'brain')
    await page.goto(VIEW_PATH)
    await expect(rootNames(page)).toHaveText(['Lung CT', 'Chest XR'])

    const expand = api.hold(
      (call) => call.path === '/entities/query/index' && sameWhere(call, childDatasets('lung')),
    )
    await treeRow(page, 'Lung CT').locator('.tree-node__chevron').click()
    await expect.poll(expand.held).toBe(1)
    await api.sendEvent(api.linkEvent('created', api.link('lung', 'chest')))
    await expect(rootNames(page)).toHaveText(['Lung CT'])
    await expand.release()

    await expect(childNames(page, 'Lung CT')).toHaveText(['Brain MR', 'Chest XR'])
  })

  test('reloads an open dataset whose reload was in flight when a link event arrived', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('tumor', 'Tumor cases')
    for (const id of ['m1', 'm2', 'm3']) api.entity(id)
    api.link('lung', 'tumor')
    api.link('lung', 'm1')
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()
    await expect(cardIds(page)).toHaveText(['m1'])
    const reloads = () => api.calls.filter(isRootsReload).length
    const before = reloads()

    const membersReload = api.hold(
      (call) => call.path === '/entities/query/index' && sameWhere(call, childDatasets('lung')),
    )
    await api.sendEvent(api.linkEvent('created', api.link('lung', 'm2')))
    await expect.poll(membersReload.held).toBe(1)
    await api.sendEvent(api.linkEvent('created', api.link('lung', 'm3')))
    await expect.poll(reloads).toBe(before + 2)
    await membersReload.release()

    await expect(cardIds(page)).toHaveText(['m1', 'm2', 'm3'])
  })

  for (const late of ['answer', 'error'] as const) {
    test(`keeps the newest top-level list when an older reload's ${late} comes last`, async ({
      page,
    }) => {
      const api = await installFakeDataApi(page)
      api.dataset('lung', 'Lung CT')
      api.dataset('brain', 'Brain MR')
      api.dataset('chest', 'Chest XR')
      api.link('lung', 'brain')
      await page.goto(VIEW_PATH)
      await expect(rootNames(page)).toHaveText(['Lung CT', 'Chest XR'])

      let reloads = 0
      const older = api.hold(
        (call) => isRootsReload(call) && ++reloads === 1,
        late === 'error' ? { status: 500, detail: 'Roots failed' } : undefined,
      )
      await api.sendEvent(api.linkEvent('created', api.link('lung', 'chest')))
      await expect.poll(older.held).toBe(1)
      await api.sendEvent(api.linkEvent('deleted', api.unlink('lung', 'brain')))
      await expect(rootNames(page)).toHaveText(['Lung CT', 'Brain MR'])

      await older.release()
      await api.settled()
      await expect(rootNames(page)).toHaveText(['Lung CT', 'Brain MR'])
      await expect(banner(page)).toHaveCount(0)
    })
  }

  test('keeps the spinner until the newest first top-level load answers', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.entity('m1')
    const ordinal = (call: ApiCall) => api.calls.filter(isRootsReload).indexOf(call) + 1
    const first = api.hold((call) => isRootsReload(call) && ordinal(call) === 1)
    const second = api.hold((call) => isRootsReload(call) && ordinal(call) === 2)
    await page.goto(VIEW_PATH)
    await expect.poll(first.held).toBe(1)
    await api.sendEvent(api.linkEvent('created', api.link('lung', 'm1')))
    await expect.poll(second.held).toBe(1)

    const answered = await api.answered()
    await first.release()
    await expect.poll(api.answered).toBeGreaterThan(answered)
    await page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 0)))
    await expect(page.getByText('Loading datasets…')).toBeVisible()

    await second.release()
    await expect(rootNames(page)).toHaveText(['Lung CT'])
  })

  test('keeps a folder member count on screen while it reloads', async ({ page }) => {
    const api = await installFakeDataApi(page)
    await seedMembers(api, 3)
    api.entity('m003')
    await page.goto(VIEW_PATH)
    const count = treeRow(page, 'Lung CT').locator('.v-chip')
    await expect(count).toHaveText('3')

    const recount = api.hold(isMemberCount('lung'))
    await api.sendEvent(api.linkEvent('created', api.link('lung', 'm003')))
    await expect.poll(recount.held).toBe(1)
    await expect(count).toHaveText('3')
    await recount.release()
    await expect(count).toHaveText('4')
  })

  test('lists the nested datasets of a dataset another client deleted at the top level', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('tumor', 'Tumor cases')
    api.link('lung', 'tumor')
    await page.goto(VIEW_PATH)
    await expect(rootNames(page)).toHaveText(['Lung CT'])

    api.remove('lung')
    await api.sendEvent(deletedEvent('lung'))

    await expect(rootNames(page)).toHaveText(['Tumor cases'])
  })

  test('deleting a dataset reloads the tree once and keeps it on screen', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.dataset('tumor', 'Tumor cases')
    api.dataset('brain', 'Brain MR')
    api.link('lung', 'tumor')
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()

    const reload = api.hold(isRootsReload)
    await page.locator('button:has(.mdi-delete-outline)').click()
    await page.getByRole('dialog').getByRole('button', { name: 'Delete' }).click()
    await expect.poll(reload.held).toBe(1)
    await expect(rootNames(page)).toHaveText(['Brain MR'])
    await expect(page.getByText('Loading datasets…')).toHaveCount(0)

    await reload.release()
    await expect(rootNames(page)).toHaveText(['Tumor cases', 'Brain MR'])
    await api.settled()
    expect(reload.held()).toBe(1)
  })

  // The local doors run with the socket down: each must clean up without the delete event.
  const deleteDoors: [string, (page: Page, api: FakeDataApi) => Promise<void>, boolean][] = [
    [
      'from the tree',
      async (page) => {
        await page.locator('button:has(.mdi-delete-outline)').click()
        await page.getByRole('dialog').getByRole('button', { name: 'Delete' }).click()
      },
      false,
    ],
    [
      'from its detail dialog',
      async (page) => {
        await page.getByRole('button', { name: 'View details' }).click()
        const detail = page.getByRole('dialog')
        await detail.getByRole('tab', { name: /Links/ }).click()
        await detail.locator('.link-id', { hasText: 'lung' }).click()
        await expect(detail.locator('.toolbar-title__value')).toHaveText('lung')
        await detail.locator('.toolbar-actions').getByRole('button', { name: 'Delete' }).click()
        await page
          .getByRole('dialog')
          .filter({ hasText: 'Delete entity?' })
          .getByRole('button', { name: 'Delete' })
          .click()
      },
      false,
    ],
    [
      'by another client',
      async (_page, api) => {
        api.remove('lung')
        await api.sendEvent(deletedEvent('lung'))
      },
      true,
    ],
  ]

  for (const [door, deleteSelected, echo] of deleteDoors) {
    test(`deleting the selected dataset ${door} returns to All datasets`, async ({ page }) => {
      const api = await installFakeDataApi(page, { echo })
      api.dataset('lung', 'Lung CT')
      api.entity('m1')
      api.link('lung', 'm1')
      // More than one page, so the unscoped list has to load records again after the delete.
      for (let index = 0; index < 120; index += 1) api.entity(`e${String(index).padStart(3, '0')}`)
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()
      await expect(cardIds(page)).toHaveText(['m1'])

      await deleteSelected(page, api)

      await expect(allDatasets(page)).toHaveClass(/tree-node__row--selected/)
      await expect(rootNames(page)).toHaveCount(0)
      await expect(resultCount(page, 121)).toBeVisible()
      await scrollGallery(page, 1)
      await expect(cardIds(page).filter({ hasText: 'e119' })).toBeVisible()
    })
  }

  test.describe(() => {
    // Shorter than one gallery row, so the scrolled-to row is the only one asking for data.
    test.use({ viewport: { width: 1280, height: 600 } })

    test('replaces the list instead of paging on when the last member is deleted', async ({
      page,
    }) => {
      const api = await installFakeDataApi(page)
      await seedMembers(api, 101)
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()
      await expect(resultCount(page, 101)).toBeVisible()
      const refreshesBefore = api.calls.filter(isMembersIndex('lung')).length

      api.remove(memberId(100))
      await scrollGallery(page, 1)

      await expect(resultCount(page, 100)).toBeVisible()
      await expect(cardIds(page).filter({ hasText: memberId(99) })).toBeVisible()
      await api.settled()
      expect(api.calls.filter(isPageAfter(memberId(99)))).toHaveLength(1)
      expect(api.calls.filter(isMembersIndex('lung')).length - refreshesBefore).toBe(1)
    })

    test('replaces the list instead of paging on when a member in the middle leaves', async ({
      page,
    }) => {
      const api = await installFakeDataApi(page)
      await seedMembers(api, 300)
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()
      await expect(resultCount(page, 300)).toBeVisible()
      const refreshesBefore = api.calls.filter(isMembersIndex('lung')).length

      api.unlink('lung', memberId(100))
      await scrollToRowAfter(page, memberId(99))

      await expect(resultCount(page, 299)).toBeVisible()
      await expect(cardIds(page).filter({ hasText: memberId(101) })).toBeVisible()
      await api.settled()
      expect(api.calls.filter(isPageAfter(memberId(99)))).toHaveLength(1)
      expect(api.calls.filter(isMembersIndex('lung')).length - refreshesBefore).toBe(1)
    })

    test('asks once for an entity that vanished while refreshing the list fails', async ({
      page,
    }) => {
      await page.clock.install()
      const api = await installFakeDataApi(page)
      await seedMembers(api, 300)
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()
      await expect(resultCount(page, 300)).toBeVisible()

      api.unlink('lung', memberId(100))
      const refreshes = api.fail(isMembersIndex('lung'), { status: 500, detail: 'Index failed' })
      await scrollToRowAfter(page, memberId(99))
      await expect.poll(refreshes.held).toBe(1)
      await page.clock.pauseAt(Date.now() + 1000)
      await passTwoSyncs(page, api)
      // Each sync refreshes and may cost one more page load and one more refresh.
      expect(api.calls.filter(isPageAfter(memberId(99))).length).toBeLessThanOrEqual(1 + 2)
      expect(refreshes.held()).toBeLessThanOrEqual(1 + 2 * 2)

      await refreshes.release()
      await page.clock.runFor(30_000)
      await expect(resultCount(page, 299)).toBeVisible()
      await expect(cardIds(page).filter({ hasText: memberId(101) })).toBeVisible()
    })

    test('asks once for an entity the index lists but no page returns', async ({ page }) => {
      await page.clock.install()
      const api = await installFakeDataApi(page)
      await seedMembers(api, 300)
      const listed = [...Array(300).keys()].map(memberId)
      listed.splice(100, 0, 'ghost')
      let indexCalls = 0
      await page.route('**/data-api/v1/entities/query/index', (route) => {
        if (
          JSON.stringify(route.request().postDataJSON()?.where) !==
          JSON.stringify(directChildren('lung'))
        )
          return route.fallback()
        indexCalls += 1
        return route.fulfill({
          json: { items: listed, next_cursor: null, total_count: listed.length },
        })
      })
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()
      await expect(resultCount(page, 301)).toBeVisible()

      await scrollToRowAfter(page, memberId(99))
      await expect.poll(() => indexCalls).toBe(2)
      await page.clock.pauseAt(Date.now() + 1000)
      await passTwoSyncs(page, api)
      expect(api.calls.filter(isPageAfter(memberId(99))).length).toBeLessThanOrEqual(1 + 2)
      expect(indexCalls).toBeLessThanOrEqual(2 + 2 * 2)
    })

    test('loads an entity added back after it vanished once the periodic sync runs', async ({
      page,
    }) => {
      await page.clock.install()
      const api = await installFakeDataApi(page)
      await seedMembers(api, 300)
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()
      await expect(resultCount(page, 300)).toBeVisible()
      api.unlink('lung', memberId(100))
      await scrollToRowAfter(page, memberId(99))
      await expect(resultCount(page, 299)).toBeVisible()
      await page.clock.pauseAt(Date.now() + 1000)

      await api.sendEvent(api.linkEvent('created', api.link('lung', memberId(100))))
      await page.clock.runFor(400)
      await expect(resultCount(page, 300)).toBeVisible()
      await page.clock.runFor(30_000)
      await expect(async () => {
        await page.clock.runFor(200)
        await api.settled()
        await expect(cardIds(page).filter({ hasText: memberId(100) })).toBeVisible({ timeout: 100 })
      }).toPass({ timeout: 10_000 })
    })

    test('forgets vanished entities when another dataset is shown', async ({ page }) => {
      const api = await installFakeDataApi(page)
      await seedMembers(api, 300)
      api.dataset('chest', 'Chest XR')
      for (let index = 0; index < 300; index += 1) api.link('chest', memberId(index))
      await page.goto(VIEW_PATH)
      await treeRow(page, 'Lung CT').click()
      await expect(resultCount(page, 300)).toBeVisible()
      api.unlink('lung', memberId(100))
      await scrollToRowAfter(page, memberId(99))
      await expect(resultCount(page, 299)).toBeVisible()

      await treeRow(page, 'Chest XR').click()
      await expect(resultCount(page, 300)).toBeVisible()
      await scrollGallery(page, 0)
      await scrollToRowAfter(page, memberId(99))
      await expect(cardIds(page).filter({ hasText: memberId(100) })).toBeVisible()
    })
  })

  test('does not freeze when a refresh needs the page another load is fetching', async ({
    page,
  }) => {
    // Cursor paging with a server that caps pages, so a query run itself pages on.
    const api = await installFakeDataApi(page, { maxPageSize: 50 })
    api.indexStreaming = false
    await seedMembers(api, 101)
    await page.goto(VIEW_PATH)
    const secondPage = api.hold(
      (call) => call.path === '/entities/query' && call.body?.cursor === memberId(49),
    )
    await treeRow(page, 'Lung CT').click()
    await expect.poll(secondPage.held).toBe(1)

    const answeredBefore = await api.answered()
    // Another client's change refreshes the list; its run needs the same next page.
    await api.sendEvent({ resource: 'data_entity', action: 'updated', data: { id: memberId(0) } })
    await expect.poll(api.answered).toBeGreaterThan(answeredBefore)
    const responsive = page.evaluate(() => new Promise((resolve) => setTimeout(resolve, 0)))
    const frozen = new Promise((resolve) => setTimeout(() => resolve('frozen'), 5000))
    expect(await Promise.race([responsive.then(() => 'responsive'), frozen])).toBe('responsive')

    await secondPage.release()
    await api.settled()
    await scrollGallery(page, 1)
    await expect(cardIds(page).filter({ hasText: memberId(99) })).toBeVisible()
  })
})
