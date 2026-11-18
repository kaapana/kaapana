import { test, expect, type Page, type Request } from '@playwright/test'
import type { FilterNode } from '../../src/types/domain'
import { installMockBackend, VIEW_PATH } from './fixtures/mock-backend'

const isQuery = (r: Request) =>
  r.method() === 'POST' && new URL(r.url()).pathname.endsWith('/v1/entities/query')

// A query in the URL opens as existing chips, as a shared link does.
const urlWith = (query: FilterNode) => `${VIEW_PATH}?q=${encodeURIComponent(JSON.stringify(query))}`

async function openView(page: Page, query?: FilterNode) {
  await installMockBackend(page)
  if (query) {
    // Wait for the query the URL runs, so a later save() catches its own request.
    const loaded = page.waitForRequest(isQuery)
    await page.goto(urlWith(query))
    await loaded
  } else {
    await page.goto(VIEW_PATH)
  }
  await page.getByText('Filter', { exact: true }).click()
}

async function startConstraint(page: Page) {
  await openView(page)
  await page.locator('button:has(.mdi-plus)').click()
}

async function pickField(page: Page, title: string) {
  await page.getByRole('combobox', { name: 'Field' }).click()
  const option = page.getByRole('option', { name: title, exact: true })
  await expect(option).toBeVisible()
  await option.click()
}

// The selected operator's title is rendered outside the select's input.
function operator(page: Page) {
  return page.locator('.v-select').filter({ has: page.getByLabel('Operator') })
}

async function openOperatorMenu(page: Page) {
  await operator(page).click()
  return page.getByRole('option')
}

async function chooseOperator(page: Page, title: string) {
  await operator(page).click()
  await page.getByRole('option', { name: title, exact: true }).click()
}

async function save(page: Page) {
  const query = page.waitForRequest(isQuery)
  await page.locator('button:has(.mdi-check)').click()
  return (await query).postDataJSON().where
}

test.describe('query builder', () => {
  let notMocked: string[] = []

  test.beforeEach(({ page }) => {
    notMocked = []
    page.on('response', (r) => {
      if (r.status() === 501) notMocked.push(r.url())
    })
  })

  test.afterEach(() => {
    expect(notMocked, 'requests answered by the 501 catch-all').toEqual([])
  })

  test('a metadata block is a field that offers only Has key', async ({ page }) => {
    await startConstraint(page)
    await pickField(page, 'Metadata · dataset')

    const options = await openOperatorMenu(page)
    await expect(options).toHaveText(['Has key (present)'])
  })

  test('a field inside a block does not offer Has key', async ({ page }) => {
    await startConstraint(page)
    await pickField(page, 'Metadata · dataset.name')

    const options = await openOperatorMenu(page)
    await expect(options.filter({ hasText: 'Equals' })).toBeVisible()
    await expect(options.filter({ hasText: 'Has key' })).toHaveCount(0)
  })

  test('picking Links / Hierarchy selects Descendant of', async ({ page }) => {
    await startConstraint(page)
    await pickField(page, 'Links / Hierarchy')

    await expect(operator(page)).toContainText('Descendant of (recursive)')
  })

  test('a field change keeps an operator the new field also takes', async ({ page }) => {
    await startConstraint(page)
    await pickField(page, 'Metadata · dataset.name')
    await chooseOperator(page, 'Contains')
    await pickField(page, 'Entity ID')

    await expect(operator(page)).toContainText('Contains')
  })

  test('a list field offers only Includes and Not includes', async ({ page }) => {
    await startConstraint(page)
    await pickField(page, 'Metadata · dataset.tags')

    await expect(operator(page)).toContainText('Includes')
    const options = await openOperatorMenu(page)
    await expect(options).toHaveText(['Includes', 'Not includes'])
  })

  test('picking a metadata block selects Has key and asks for no value', async ({ page }) => {
    await startConstraint(page)
    await pickField(page, 'Metadata · dataset')

    await expect(operator(page)).toContainText('Has key (present)')
    await expect(page.getByLabel(/^Value/)).toHaveCount(0)
  })

  test('editing an existing condition keeps its operator', async ({ page }) => {
    await openView(page)
    await page.getByRole('button', { name: 'Examples' }).click()
    await page.getByText('Entities not in any dataset').click()
    await page.getByRole('button', { name: /^links no incoming link/ }).click()

    // Not the first operator for links, so a reset would show.
    await expect(operator(page)).toContainText('No incoming link of type')
  })

  // The two below carry operators the builder would not offer for their field;
  // an opened chip must still be saved as it was.
  test('an opened Equals chip on a block is saved unchanged', async ({ page }) => {
    const chip: FilterNode = { type: 'filter', field: 'metadata.dataset', op: 'eq', value: 'x' }
    await openView(page, chip)
    await page.getByRole('button', { name: /^metadata\.dataset eq/ }).click()

    expect(await save(page)).toEqual(chip)
  })

  test('an opened In list chip on a boolean field is saved unchanged', async ({ page }) => {
    const chip: FilterNode = {
      type: 'filter',
      field: 'metadata.dataset.flag',
      op: 'in',
      value: [true],
    }
    const hints = page.waitForResponse('**/metadata/keys/dataset/fields')
    await openView(page, chip)
    await hints
    await page.getByRole('button', { name: /^metadata\.dataset\.flag in/ }).click()

    expect(await save(page)).toEqual(chip)
  })

  // The one correction an opened chip always had: list fields take only list operators.
  test('an opened Equals chip on a list field switches to Includes', async ({ page }) => {
    const hints = page.waitForResponse('**/metadata/keys/dataset/fields')
    await openView(page, { type: 'filter', field: 'metadata.dataset.tags', op: 'eq', value: 'x' })
    await hints
    await page.getByRole('button', { name: /^metadata\.dataset\.tags eq/ }).click()

    await expect(operator(page)).toContainText('Includes')
  })

  test('a Has key chip opened before the field hints arrive keeps Has key', async ({ page }) => {
    let releaseHints = () => {}
    const hintsHeld = new Promise<void>((resolve) => (releaseHints = resolve))
    await installMockBackend(page)
    await page.route('**/data-api/v1/metadata/keys', async (route) => {
      await hintsHeld
      await route.fallback()
    })
    await page.goto(urlWith({ type: 'filter', field: 'metadata.dataset', op: 'has_key' }))
    await page.getByText('Filter', { exact: true }).click()
    await page.getByRole('button', { name: /^metadata\.dataset has key/ }).click()

    await expect(operator(page)).toContainText('Has key (present)')
    releaseHints()
  })

  test('a Has key condition is sent with the bare key', async ({ page }) => {
    await startConstraint(page)
    await pickField(page, 'Metadata · dataset')

    expect(await save(page)).toEqual({ type: 'filter', field: 'metadata.dataset', op: 'has_key' })
  })

  test('Matches says how its wildcard works and is sent as matches', async ({ page }) => {
    await startConstraint(page)
    await pickField(page, 'Metadata · dataset.name')
    const value = page.getByRole('combobox', { name: /^Value/ })
    await chooseOperator(page, 'Contains')
    await expect(value).toHaveAttribute('placeholder', 'Provide a value, JSON, or comma list')

    await chooseOperator(page, 'Matches (* wildcard)')
    await expect(value).toHaveAttribute(
      'placeholder',
      'Text; * matches anything, \\* is a literal *',
    )
    await value.fill('T2\\* GRE*')

    expect(await save(page)).toEqual({
      type: 'filter',
      field: 'metadata.dataset.name',
      op: 'matches',
      value: 'T2\\* GRE*',
    })
  })

  for (const typed of ['a,b*', 'true', '5', '["a*"]', ' a* ']) {
    test(`a Matches value ${JSON.stringify(typed)} is sent as typed`, async ({ page }) => {
      await startConstraint(page)
      await pickField(page, 'Metadata · dataset.name')
      await chooseOperator(page, 'Matches (* wildcard)')
      await page.getByRole('combobox', { name: /^Value/ }).fill(typed)

      expect((await save(page)).value).toBe(typed)
    })
  }

  test('a Matches chip from a link survives editing it and adding a chip', async ({ page }) => {
    const chip: FilterNode = {
      type: 'filter',
      field: 'metadata.dataset.name',
      op: 'matches',
      value: '*.nii,*.gz',
    }
    await openView(page, chip)
    await page.getByRole('button', { name: /^metadata\.dataset\.name matches/ }).click()
    expect(await save(page)).toEqual(chip)

    await page.locator('button:has(.mdi-plus)').click()
    await pickField(page, 'Metadata · dataset')
    const hasKey: FilterNode = { type: 'filter', field: 'metadata.dataset', op: 'has_key' }
    expect(await save(page)).toEqual({ type: 'group', op: 'and', children: [chip, hasKey] })
  })
})
