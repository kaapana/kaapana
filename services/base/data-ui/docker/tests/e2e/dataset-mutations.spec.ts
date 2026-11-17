import { test, expect, type Page } from '@playwright/test'
import { VIEW_PATH } from './fixtures/mock-backend'
import { installFakeDataApi, type FakeDataApi } from './fixtures/fake-data-api'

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

const linkCalls = (api: FakeDataApi) =>
  api.calls
    .filter((call) => call.path.includes('/links'))
    .map((call) => `${call.method} ${call.path}`)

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
    await api.settled()
    const callsBefore = api.calls.length

    const dialog = await moveSelectedDataset(page, 'Lung CT')

    await expect(dialog).toBeHidden()
    expect(linkCalls(api)).toEqual([])
    await expect(childNames(page, 'Lung CT')).toHaveText(['Brain MR'])
    const parentFetches = api.calls
      .slice(callsBefore)
      .filter((call) => call.method === 'GET' && call.path === '/entities/lung')
    expect(parentFetches).toHaveLength(1)
  })

  test('keeps the old parent and shows the reason when linking the new one fails', async ({
    page,
  }) => {
    const api = await setUpNestedBrain(page)

    // Another client nests Chest XR under Brain MR while the dialog is open.
    const dialog = await moveSelectedDataset(page, 'Chest XR', () => api.link('brain', 'chest'))

    await expect(dialog.locator('.v-alert')).toHaveText('Link would create a cycle')
    expect(linkCalls(api)).toEqual(['POST /entities/chest/links'])
    await expect(childNames(page, 'Lung CT')).toHaveText(['Brain MR'])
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

    await page.getByRole('button', { name: 'Add entities' }).click()
    const dialog = page.getByRole('dialog')
    await dialog.locator('.add-entities__cell').filter({ hasText: 'brain' }).click()
    await dialog.getByRole('button', { name: 'Add 1 to dataset' }).click()

    await expect(dialog).toBeHidden()
    await expect(rootNames(page)).toHaveText(['Lung CT'])
  })

  test('names the reason when adding a member fails', async ({ page }) => {
    await setUpNestedBrain(page)

    await page.getByRole('button', { name: 'Add entities' }).click()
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
    await page.locator('.tree-node__row--root').click()
    const detail = await openLinksTab(page, 'tumor')
    await expect(detail.locator('.link-row .link-id')).toHaveText(['m2', 'lung'])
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
})
