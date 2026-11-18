import { test, expect, type Locator, type Page } from '@playwright/test'
import { VIEW_PATH } from './fixtures/mock-backend'
import type { EntityLink } from '../../src/types/domain'
import { installFakeDataApi, type ApiCall, type FakeDataApi } from './fixtures/fake-data-api'

const rootNames = (page: Page) =>
  page.locator('.entity-tree__list > .tree-node > .tree-node__row .tree-node__name')
const childNames = (page: Page, parent: string) =>
  page
    .locator('.entity-tree__list > .tree-node')
    .filter({ hasText: parent })
    .locator('.tree-node .tree-node__name')
const treeRow = (page: Page, name: string) =>
  page.locator('.tree-node__row').filter({ hasText: name })
const card = (page: Page, id: string) =>
  page.locator('.entity-card').filter({ has: page.locator('.entity-id', { hasText: id }) })
const banner = (page: Page) => page.locator('.entities-page > .v-alert')
const dialogTitled = (page: Page, title: string) =>
  page.getByRole('dialog').filter({ hasText: title })
// The toolbar's button: an empty dataset offers a second one once its empty list has loaded.
const addEntitiesButton = (page: Page) => page.getByRole('button', { name: 'Add entities' }).first()
const memberId = (index: number) => `m${String(index).padStart(3, '0')}`
const linkBadge = (detail: Locator) => detail.getByRole('tab', { name: /Links/ }).locator('.v-chip')
const outgoingSection = (detail: Locator) => detail.locator('.link-section').nth(0)
const incomingSection = (detail: Locator) => detail.locator('.link-section').nth(1)

const linkCalls = (api: FakeDataApi) =>
  api.calls
    .filter((call) => call.path.includes('/links'))
    .map((call) => `${call.method} ${call.path}${call.method === 'GET' ? `?${call.params}` : ''}`)
const parentLookup = 'GET /entities/brain/links?direction=incoming&link_type=contains&limit=1000'
const isLinkRead = (id: string) => (call: ApiCall) =>
  call.method === 'GET' && call.path.startsWith(`/entities/${id}/links`)
const reads = (api: FakeDataApi, path: string) =>
  api.calls.filter((call) => call.method === 'GET' && call.path === path).length
const isNextLinkPage = (call: ApiCall) => call.method === 'GET' && call.params.has('cursor')
const isLinkPage = (id: string) => (call: ApiCall) =>
  call.method === 'GET' && call.path === `/entities/${id}/links`
const isNextLinkPageOf = (id: string) => (call: ApiCall) =>
  isLinkPage(id)(call) && call.params.has('cursor')
const isLinkCounts = (id: string) => (call: ApiCall) =>
  call.method === 'GET' && call.path === `/entities/${id}/links/counts`

// The first `count` calls `match` matches.
function firstCalls(match: (call: ApiCall) => boolean, count: number) {
  let seen = 0
  return (call: ApiCall) => match(call) && ++seen <= count
}

const linkOf = (id: string, source: string, target: string, type = 'contains'): EntityLink => ({
  id,
  source_id: source,
  target_id: target,
  link_type: type,
  properties: {},
})

// Answers a links lookup with `items`, whatever it asked for: a server that filters wrongly.
async function answerLinksWith(page: Page, entityId: string, items: EntityLink[]) {
  await page.route(new RegExp(`/data-api/v1/entities/${entityId}/links\\?`), (route) =>
    route.fulfill({ json: { items, next_cursor: null } }),
  )
}

async function openLinksTab(page: Page, id: string) {
  await card(page, id).getByRole('button', { name: 'View details' }).click()
  const detail = page.getByRole('dialog')
  await detail.getByRole('tab', { name: /Links/ }).click()
  return detail
}

async function moveSelectedDataset(page: Page, destination: string, before?: () => void) {
  await page.locator('button:has(.mdi-folder-move-outline)').click()
  const dialog = dialogTitled(page, 'Move dataset')
  // The selected title covers the select's input.
  await dialog.locator('.v-select').click()
  await page.getByRole('option', { name: destination }).click()
  before?.()
  await dialog.getByRole('button', { name: 'Move' }).click()
  return dialog
}

async function setUpNestedBrain(page: Page, echo = true) {
  const api = await installFakeDataApi(page, { echo })
  api.dataset('lung', 'Lung CT')
  api.dataset('brain', 'Brain MR')
  api.dataset('chest', 'Chest XR')
  api.link('lung', 'brain')
  await page.goto(VIEW_PATH)
  await treeRow(page, 'Lung CT').locator('.tree-node__chevron').click()
  await treeRow(page, 'Brain MR').click()
  return api
}

test.describe('moving a dataset', () => {
  test('links the new parent before unlinking the old one and reloads both', async ({ page }) => {
    // Socket down: the move has to reload the tree by itself.
    const api = await setUpNestedBrain(page, false)

    const dialog = await moveSelectedDataset(page, 'Chest XR')

    await expect(dialog).toBeHidden()
    expect(linkCalls(api)).toEqual([
      parentLookup,
      'POST /entities/chest/links',
      'DELETE /entities/lung/links/link-1',
    ])
    await expect(rootNames(page)).toHaveText(['Lung CT', 'Chest XR'])
    await expect(childNames(page, 'Lung CT')).toHaveCount(0)
    await treeRow(page, 'Chest XR').locator('.tree-node__chevron').click()
    await expect(childNames(page, 'Chest XR')).toHaveText(['Brain MR'])
  })

  test('changes nothing when the destination is the current parent', async ({ page }) => {
    const api = await setUpNestedBrain(page)

    const dialog = await moveSelectedDataset(page, 'Lung CT')

    await expect(dialog).toBeHidden()
    expect(linkCalls(api)).toEqual([parentLookup])
    await expect(childNames(page, 'Lung CT')).toHaveText(['Brain MR'])
  })

  test('keeps the old parent and shows the reason when linking the new one fails', async ({
    page,
  }) => {
    const api = await setUpNestedBrain(page)

    // Another client nests Chest XR under Brain MR while the dialog is open.
    const dialog = await moveSelectedDataset(page, 'Chest XR', () => api.link('brain', 'chest'))

    await expect(dialog.locator('.v-alert')).toHaveText('Link would create a cycle')
    expect(linkCalls(api)).toEqual([parentLookup, 'POST /entities/chest/links'])
    await expect(childNames(page, 'Lung CT')).toHaveText(['Brain MR'])
  })

  test('unlinks the parents of every page of the lookup', async ({ page }) => {
    // Pages of two stand in for the server's limit of 1,000.
    const api = await installFakeDataApi(page, { echo: false, maxPageSize: 2 })
    for (const [id, name] of [
      ['lung', 'Lung CT'],
      ['chest', 'Chest XR'],
      ['heart', 'Heart US'],
      ['brain', 'Brain MR'],
      ['spine', 'Spine CT'],
    ] as const) {
      api.dataset(id, name)
    }
    for (const parent of ['lung', 'chest', 'heart']) api.link(parent, 'brain')
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').locator('.tree-node__chevron').click()
    await treeRow(page, 'Brain MR').click()

    const dialog = await moveSelectedDataset(page, 'Spine CT')

    await expect(dialog).toBeHidden()
    expect(linkCalls(api)).toEqual([
      parentLookup,
      expect.stringMatching(
        /^GET \/entities\/brain\/links\?direction=incoming&link_type=contains&cursor=[\w-]+&limit=1000$/,
      ),
      'POST /entities/spine/links',
      'DELETE /entities/chest/links/link-2',
      'DELETE /entities/heart/links/link-3',
      'DELETE /entities/lung/links/link-1',
    ])
  })

  test('unlinks only the parent links a wrong lookup answer holds', async ({ page }) => {
    const api = await setUpNestedBrain(page, false)
    await answerLinksWith(page, 'brain', [
      linkOf('link-1', 'lung', 'brain'),
      linkOf('other-type', 'lung', 'brain', 'related'),
      linkOf('other-target', 'lung', 'chest'),
    ])

    const dialog = await moveSelectedDataset(page, 'Chest XR')

    await expect(dialog).toBeHidden()
    // The lookup itself went to the wrong answer, not to the fake.
    expect(linkCalls(api)).toEqual([
      'POST /entities/chest/links',
      'DELETE /entities/lung/links/link-1',
    ])
  })
})

test.describe('dataset members', () => {
  test('adding a top-level dataset as a member removes it from the top level', async ({ page }) => {
    // Socket down: adding has to reload the tree by itself.
    const api = await installFakeDataApi(page, { echo: false })
    api.dataset('lung', 'Lung CT')
    api.dataset('brain', 'Brain MR')
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()

    await addEntitiesButton(page).click()
    const dialog = page.getByRole('dialog')
    await dialog.locator('.add-entities__cell').filter({ hasText: 'brain' }).click()
    await dialog.getByRole('button', { name: 'Add 1 to dataset' }).click()

    await expect(dialog).toBeHidden()
    await expect(rootNames(page)).toHaveText(['Lung CT'])
  })

  test('names the reason when adding a member fails', async ({ page }) => {
    await setUpNestedBrain(page)

    await addEntitiesButton(page).click()
    const dialog = page.getByRole('dialog')
    await dialog.locator('.add-entities__cell').filter({ hasText: 'lung' }).click()
    await dialog.getByRole('button', { name: 'Add 1 to dataset' }).click()

    await expect(banner(page)).toHaveText(
      'Failed to add 1 of 1 entities: Link would create a cycle',
    )
  })

  test('reloads a nested dataset after removing its members in the accordion', async ({ page }) => {
    // Socket down: removing has to reload the panel by itself.
    const api = await installFakeDataApi(page, { echo: false })
    api.dataset('lung', 'Lung CT')
    api.dataset('tumor', 'Tumor cases')
    api.entity('m1')
    api.entity('m2')
    api.link('lung', 'tumor')
    api.link('tumor', 'm1')
    api.link('tumor', 'm2')
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()
    const panel = page.locator('.v-expansion-panel').filter({ hasText: 'Tumor cases' })
    await panel.locator('.v-expansion-panel-title').click()
    await expect(panel.locator('.entity-id')).toHaveText(['m1', 'm2'])

    await card(page, 'm1').locator('.entity-card__select').click()
    await page.getByRole('button', { name: 'Remove (1)' }).click()
    await dialogTitled(page, 'Remove from dataset?').getByRole('button', { name: 'Remove' }).click()

    await expect(panel.locator('.entity-id')).toHaveText(['m2'])
    expect(linkCalls(api)).toEqual([
      'GET /entities/tumor/links?direction=outgoing&link_type=contains&peer_id=m1',
      'DELETE /entities/tumor/links/link-2',
    ])
    await page.locator('.tree-node__row--root').click()
    const detail = await openLinksTab(page, 'tumor')
    await expect(detail.locator('.link-row .link-id')).toHaveText(['m2', 'lung'])
  })

  test('looks up the links of several members in one page of the dataset', async ({ page }) => {
    const api = await installFakeDataApi(page, { echo: false })
    api.dataset('lung', 'Lung CT')
    for (const id of ['m1', 'm2', 'm3', 'm4']) {
      api.entity(id)
      api.link('lung', id)
    }
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()
    for (const id of ['m1', 'm2', 'm4']) {
      await card(page, id).locator('.entity-card__select').click()
    }

    await page.getByRole('button', { name: 'Remove (3)' }).click()
    await dialogTitled(page, 'Remove from dataset?').getByRole('button', { name: 'Remove' }).click()

    await expect(page.locator('.content-layout__main .entity-id')).toHaveText(['m3'])
    expect(linkCalls(api)).toEqual([
      'GET /entities/lung/links?direction=outgoing&link_type=contains&limit=1000',
      'DELETE /entities/lung/links/link-1',
      'DELETE /entities/lung/links/link-2',
      'DELETE /entities/lung/links/link-4',
    ])
  })

  test('removes only the member links a wrong lookup answer holds', async ({ page }) => {
    const api = await installFakeDataApi(page, { echo: false })
    api.dataset('lung', 'Lung CT')
    for (const id of ['m1', 'm2', 'm3']) {
      api.entity(id)
      api.link('lung', id)
    }
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()
    for (const id of ['m1', 'm2']) {
      await card(page, id).locator('.entity-card__select').click()
    }
    await answerLinksWith(page, 'lung', [
      linkOf('link-1', 'lung', 'm1'),
      linkOf('link-2', 'lung', 'm2'),
      linkOf('link-3', 'lung', 'm3'),
      linkOf('other-type', 'lung', 'm1', 'related'),
      linkOf('other-source', 'chest', 'm2'),
    ])

    await page.getByRole('button', { name: 'Remove (2)' }).click()
    await dialogTitled(page, 'Remove from dataset?').getByRole('button', { name: 'Remove' }).click()

    await expect(page.locator('.content-layout__main .entity-id')).toHaveText(['m3'])
    expect(linkCalls(api).filter((call) => call.startsWith('DELETE'))).toEqual([
      'DELETE /entities/lung/links/link-1',
      'DELETE /entities/lung/links/link-2',
    ])
    await expect(banner(page)).toHaveCount(0)
  })

  test('names the reason when removing a member fails', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.entity('m1')
    api.link('lung', 'm1')
    await page.goto(VIEW_PATH)
    await treeRow(page, 'Lung CT').click()
    await card(page, 'm1').locator('.entity-card__select').click()

    api.remove('lung')
    await page.getByRole('button', { name: 'Remove (1)' }).click()
    await dialogTitled(page, 'Remove from dataset?').getByRole('button', { name: 'Remove' }).click()

    await expect(banner(page)).toHaveText('Failed to remove 1 membership link(s): Entity not found')
  })
})

test.describe('links tab', () => {
  test('drops the link to an entity another client deleted', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (const id of ['m1', 'm2']) {
      api.entity(id)
      api.link('lung', id)
    }
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    await expect(detail.locator('.link-row .link-id')).toHaveText(['m1', 'm2'])

    // The server removes the links with the entity and sends only the entity event.
    api.remove('m1')
    await api.sendEvent({ resource: 'data_entity', action: 'deleted', data: { id: 'm1' } })

    await expect(detail.locator('.link-row .link-id')).toHaveText(['m2'])
    await expect(linkBadge(detail)).toHaveText('1')
  })

  test('reloads the links once for many deletes, whatever the number of cached entities', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.entity('m1')
    api.link('lung', 'm1')
    for (let index = 0; index < 60; index += 1) api.entity(memberId(index))
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    await expect(detail.locator('.link-row .link-id')).toHaveText(['m1'])
    await api.settled()
    const lungLinkReads = () => api.calls.filter(isLinkRead('lung')).length
    const readsBefore = lungLinkReads()

    const batch = []
    for (let index = 0; index < 25; index += 1) {
      api.remove(memberId(index))
      batch.push({
        resource: 'data_entity',
        action: 'deleted',
        data: { id: memberId(index) },
      } as const)
    }
    await api.sendEvent({ batch })

    await expect.poll(lungLinkReads).toBe(readsBefore + 3)
    // A delete must not cost a step per cached entity: no per-entity link revision is touched.
    const revisions = await page.evaluate(() => {
      type App = {
        config: {
          globalProperties: {
            $pinia: { state: { value: Record<string, { linkRevisions: object }> } }
          }
        }
      }
      const app = (document.querySelector('#app') as unknown as { __vue_app__: App }).__vue_app__
      return Object.keys(app.config.globalProperties.$pinia.state.value.entities!.linkRevisions)
        .length
    })
    expect(revisions).toBe(0)
  })

  test('shows why removing a link failed', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.entity('m1')
    api.link('lung', 'm1')
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')

    api.unlink('lung', 'm1')
    await detail
      .locator('.link-row')
      .filter({ hasText: 'm1' })
      .locator('button:has(.mdi-delete)')
      .click()

    await expect(detail.getByText('Link not found')).toBeVisible()
    await detail.locator('.link-id', { hasText: 'm1' }).click()
    await expect(detail.locator('.toolbar-title__value')).toHaveText('m1')
    await detail.getByRole('tab', { name: /Links/ }).click()
    await expect(detail.getByText('No outgoing links yet.')).toBeVisible()
    await expect(detail.getByText('Link not found')).toHaveCount(0)
  })

  test('shows why the links could not be loaded', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    await page.goto(VIEW_PATH)
    api.fail(isLinkPage('lung'), { status: 500, detail: 'Links failed' })

    const detail = await openLinksTab(page, 'lung')

    await expect(detail.locator('.v-alert')).toHaveText(['Links failed'])
  })

  test('shows why the links could not be counted', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 250; index += 1) {
      api.entity(memberId(index))
      api.link('lung', memberId(index))
    }
    api.entity('scan')
    await page.goto(VIEW_PATH)
    const counting = api.fail(isLinkCounts('lung'), { status: 500, detail: 'Counts failed' })

    const detail = await openLinksTab(page, 'lung')

    await expect(linkBadge(detail)).toHaveText('!')
    await expect(detail.locator('.v-alert')).toHaveText([
      'Could not count the links: Counts failed',
      'No incoming links yet.',
    ])
    // Without counts the loaded rows are a lower bound for a type with more pages.
    await expect(outgoingSection(detail).locator('.link-group__header')).toHaveText([
      /contains\s*200\+ links/,
    ])

    await counting.release()
    await api.sendEvent(api.linkEvent('created', api.link('scan', 'lung', 'related')))
    await expect(linkBadge(detail)).toHaveText('251')
    await expect(detail.locator('.v-alert')).toHaveCount(0)
    await expect(outgoingSection(detail).locator('.link-group__header')).toHaveText([
      /contains\s*250 links/,
    ])
  })

  test('drops the row of a removed link before the links reload', async ({ page }) => {
    await page.clock.install()
    // Socket down: the removal itself has to reload the links.
    const api = await installFakeDataApi(page, { echo: false })
    api.dataset('lung', 'Lung CT')
    for (const id of ['m1', 'm2']) {
      api.entity(id)
      api.link('lung', id)
    }
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    await expect(detail.locator('.link-row .link-id')).toHaveText(['m1', 'm2'])
    await page.clock.pauseAt(Date.now() + 1000)
    await api.settled()
    const lungLinkReads = () => api.calls.filter(isLinkRead('lung')).length
    const readsBefore = lungLinkReads()

    await detail
      .locator('.link-row')
      .filter({ hasText: 'm1' })
      .locator('button:has(.mdi-delete)')
      .click()

    await expect(detail.locator('.link-row .link-id')).toHaveText(['m2'])
    await api.settled()
    expect(lungLinkReads()).toBe(readsBefore)
    await page.clock.runFor(400)
    await expect(linkBadge(detail)).toHaveText('1')
  })

  test('shows the validation messages of a rejected link', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    await page.goto(VIEW_PATH)
    await page.route('**/data-api/v1/entities/lung/links', (route) =>
      route.fulfill({
        status: 422,
        json: {
          detail: [
            {
              loc: ['body', 'target_id'],
              msg: 'Input should be a valid UUID',
              type: 'uuid_parsing',
            },
            { loc: ['body', 'link_type'], msg: 'Field required', type: 'missing' },
          ],
        },
      }),
    )
    const detail = await openLinksTab(page, 'lung')

    await detail.getByRole('button', { name: 'Add child (contains)' }).click()
    await detail.getByLabel('Target entity UUID').fill('not-a-uuid')
    await detail.getByRole('button', { name: 'Add link' }).click()

    await expect(detail.getByText('Input should be a valid UUID; Field required')).toBeVisible()
  })

  test('pages both directions with Load more and counts every link in the tab badge', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 250; index += 1) {
      api.entity(memberId(index))
      api.link('lung', memberId(index))
    }
    api.entity('scan')
    api.link('lung', 'scan', 'related')
    api.dataset('chest', 'Chest XR')
    api.link('chest', 'lung')
    api.link('scan', 'lung', 'related')
    await page.goto(VIEW_PATH)

    const detail = await openLinksTab(page, 'lung')

    await expect(linkBadge(detail)).toHaveText('253')
    const outgoing = outgoingSection(detail)
    await expect(outgoing.locator('.link-row')).toHaveCount(200)
    await expect(outgoing.locator('.link-group__header')).toHaveText([/contains\s*250 links/])
    const incoming = incomingSection(detail)
    await expect(incoming.locator('.link-row .link-id')).toHaveText(['chest', 'scan'])
    await expect(incoming.locator('.link-group__header .v-chip')).toHaveText([
      'contains',
      'related',
    ])
    await expect(incoming.getByRole('button', { name: 'Load more' })).toHaveCount(0)

    await outgoing.getByRole('button', { name: 'Load more' }).click()

    await expect(outgoing.locator('.link-row .link-id')).toHaveText([
      ...[...Array(250).keys()].map(memberId),
      'scan',
    ])
    await expect(outgoing.locator('.link-group__header')).toHaveText([
      /contains\s*250 links/,
      /related\s*1 link$/,
    ])
    await expect(outgoing.getByRole('button', { name: 'Load more' })).toHaveCount(0)
  })

  test('reloads once for a burst of link events of the open entity', async ({ page }) => {
    await page.clock.install()
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (const id of ['m1', 'm2', 'm3', 'm4', 'x', 'y']) api.entity(id)
    api.link('lung', 'm1')
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    await expect(detail.locator('.link-row .link-id')).toHaveText(['m1'])
    await expect(linkBadge(detail)).toHaveText('1')
    await page.clock.pauseAt(Date.now() + 1000)
    await api.settled()
    const countsBefore = reads(api, '/entities/lung/links/counts')
    const pagesBefore = reads(api, '/entities/lung/links')
    const handledBefore = await api.handled()

    // The event bus also sends several events in one frame.
    const frames = [
      api.linkEvent('created', api.link('lung', 'm2')),
      api.linkEvent('created', api.link('x', 'y')),
      {
        batch: [
          api.linkEvent('created', api.link('m3', 'lung', 'related')),
          api.linkEvent('created', api.link('lung', 'm4')),
        ],
      },
    ]
    for (const [index, frame] of frames.entries()) {
      await api.sendEvent(frame)
      await expect.poll(api.handled).toBe(handledBefore + index + 1)
      // Less than the quiet gap the reload waits for, after every frame.
      await page.clock.runFor(100)
      await api.settled()
      expect(reads(api, '/entities/lung/links/counts')).toBe(countsBefore)
    }
    await page.clock.runFor(400)

    await expect(detail.locator('.link-row .link-id')).toHaveText(['m1', 'm2', 'm4', 'm3'])
    await expect(linkBadge(detail)).toHaveText('4')
    await api.settled()
    expect(reads(api, '/entities/lung/links/counts') - countsBefore).toBe(1)
    expect(reads(api, '/entities/lung/links') - pagesBefore).toBe(2)
  })

  test('reloads within 2 s while link events of the open entity keep coming', async ({ page }) => {
    await page.clock.install()
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 10; index += 1) api.entity(`s${index}`)
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    await expect(linkBadge(detail)).toHaveText('0')
    await page.clock.pauseAt(Date.now() + 1000)
    await api.settled()
    const counts = () => reads(api, '/entities/lung/links/counts')
    const countsBefore = counts()
    const handledBefore = await api.handled()

    // One event every 200 ms, never the 400 ms gap the coalescing waits for.
    for (let index = 0; index < 10; index += 1) {
      await api.sendEvent(api.linkEvent('created', api.link('lung', `s${index}`)))
      await expect.poll(api.handled).toBe(handledBefore + index + 1)
      expect(counts()).toBe(countsBefore)
      await page.clock.runFor(200)
    }

    await expect.poll(counts).toBe(countsBefore + 1)
    await expect(linkBadge(detail)).toHaveText('10')
  })

  test('continues after links another client deleted while the tab is open', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 250; index += 1) {
      api.entity(memberId(index))
      api.link('lung', memberId(index))
    }
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    const outgoing = outgoingSection(detail)
    await expect(outgoing.locator('.link-row')).toHaveCount(200)

    // No events: the next page starts after the deleted last row.
    api.unlink('lung', memberId(199))
    api.unlink('lung', memberId(210))
    await outgoing.getByRole('button', { name: 'Load more' }).click()

    const kept = [...Array(250).keys()].filter((index) => index !== 210).map(memberId)
    await expect(outgoing.locator('.link-row .link-id')).toHaveText(kept)
    await expect(detail.locator('.v-alert')).toHaveText(['No incoming links yet.'])

    // A link event reloads the list without dropping the rows "Load more" added.
    await api.sendEvent(api.linkEvent('deleted', api.unlink('lung', memberId(100))))
    const left = kept.filter((id) => id !== memberId(100) && id !== memberId(199))
    await expect(outgoing.locator('.link-row .link-id')).toHaveText(left)
  })

  test('keeps more loaded rows than one page holds when a link event reloads them', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    const member = (index: number) => `n${String(index).padStart(4, '0')}`
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 1250; index += 1) {
      api.entity(member(index))
      api.link('lung', member(index))
    }
    api.entity('scan')
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    const outgoing = outgoingSection(detail)
    // Rendering 1,200 rows can outlast the default 5 s on a loaded machine.
    const slow = { timeout: 30_000 }
    for (let shown = 400; shown <= 1200; shown += 200) {
      await outgoing.getByRole('button', { name: 'Load more' }).click()
      await expect(outgoing.locator('.link-row')).toHaveCount(shown, slow)
    }
    const callsBefore = api.calls.length

    await api.sendEvent(api.linkEvent('created', api.link('scan', 'lung', 'related')))

    await expect(incomingSection(detail).locator('.link-row .link-id')).toHaveText(['scan'], slow)
    await expect(outgoing.locator('.link-row')).toHaveCount(1200, slow)
    await expect(outgoing.locator('.link-row .link-id').last()).toHaveText(member(1199), slow)
    const outgoingPages = api.calls
      .slice(callsBefore)
      .filter((call) => call.params.get('direction') === 'outgoing')
      .map((call) => call.params.get('limit'))
    expect(outgoingPages).toEqual(['1000', '200'])
  })

  test('asks for one page at a time', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 250; index += 1) {
      api.entity(memberId(index))
      api.link('lung', memberId(index))
    }
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    const outgoing = outgoingSection(detail)
    await expect(outgoing.locator('.link-row')).toHaveCount(200)

    const nextPage = api.hold(isNextLinkPage)
    const loadMore = outgoing.getByRole('button', { name: 'Load more' })
    await loadMore.click()
    await expect.poll(nextPage.held).toBe(1)
    // A keyboard press reaches the busy button, which ignores the pointer.
    await loadMore.dispatchEvent('click')
    await nextPage.release()

    await expect(outgoing.locator('.link-row .link-id')).toHaveText(
      [...Array(250).keys()].map(memberId),
    )
    expect(api.calls.filter(isNextLinkPage)).toHaveLength(1)
  })

  test('drops a Load more page that a reload after a link event overtook', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 250; index += 1) {
      api.entity(memberId(index))
      api.link('lung', memberId(index))
    }
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    const outgoing = outgoingSection(detail)
    await expect(outgoing.locator('.link-row')).toHaveCount(200)

    const nextPage = api.hold(isNextLinkPage)
    await outgoing.getByRole('button', { name: 'Load more' }).click()
    await expect.poll(nextPage.held).toBe(1)
    await api.sendEvent(api.linkEvent('deleted', api.unlink('lung', memberId(150))))
    await expect(outgoing.locator('.link-row .link-id').nth(150)).toHaveText(memberId(151))
    await nextPage.release()
    await api.settled()
    await expect(outgoing.locator('.link-row')).toHaveCount(200)
    await outgoing.getByRole('button', { name: 'Load more' }).click()

    const kept = [...Array(250).keys()].filter((index) => index !== 150).map(memberId)
    await expect(outgoing.locator('.link-row .link-id')).toHaveText(kept)
  })

  test('keeps a Load more of the entity it navigated away from to that entity', async ({
    page,
  }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    for (let index = 0; index < 250; index += 1) {
      api.entity(memberId(index))
      api.link('lung', memberId(index))
    }
    for (let index = 0; index < 300; index += 1) {
      api.entity(`k${String(index).padStart(3, '0')}`)
      api.link(memberId(0), `k${String(index).padStart(3, '0')}`)
    }
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    const outgoing = outgoingSection(detail)
    await expect(outgoing.locator('.link-row')).toHaveCount(200)
    const lungPage = api.hold(isNextLinkPageOf('lung'), { status: 500, detail: 'Lung page failed' })
    await outgoing.getByRole('button', { name: 'Load more' }).click()
    await expect.poll(lungPage.held).toBe(1)

    await outgoing.locator('.link-id', { hasText: memberId(0) }).click()
    await expect(detail.locator('.toolbar-title__value')).toHaveText(memberId(0))
    await detail.getByRole('tab', { name: /Links/ }).click()
    await expect(outgoing.locator('.link-row')).toHaveCount(200)
    // Its own list loads more while the old entity's page is still out.
    await outgoing.getByRole('button', { name: 'Load more' }).click()
    await expect(outgoing.locator('.link-row')).toHaveCount(300)
    await lungPage.release()
    await api.settled()

    await expect(detail.locator('.links-tab .v-alert')).toHaveCount(0)
  })

  test('keeps the newest links when an older reload answers last', async ({ page }) => {
    const api = await installFakeDataApi(page)
    api.dataset('lung', 'Lung CT')
    api.entity('scan')
    await page.goto(VIEW_PATH)
    const detail = await openLinksTab(page, 'lung')
    await expect(detail.locator('.v-alert')).toHaveText([
      'No outgoing links yet.',
      'No incoming links yet.',
    ])

    // The counts and both pages of the first reload.
    const older = api.hold(firstCalls(isLinkRead('lung'), 3))
    await api.sendEvent(api.linkEvent('created', api.link('lung', 'scan', 'related')))
    await expect.poll(older.held).toBe(3)
    const answered = await api.answered()
    await api.sendEvent(api.linkEvent('deleted', api.unlink('lung', 'scan')))
    // The newer reload's counts and pages land while the older pages are held.
    await expect.poll(api.answered).toBeGreaterThanOrEqual(answered + 3)
    await older.release()
    await api.settled()

    await expect(detail.locator('.link-row')).toHaveCount(0)
    await expect(linkBadge(detail)).toHaveText('0')
  })
})
