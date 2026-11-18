import { test, expect, type Locator, type Page, type Route } from '@playwright/test'
import { card, dialog, openRunForm, openWorkflows } from './fixtures/helpers'
import { defaultMockData, task, workflow, type MockRecorder } from './fixtures/mock-backend'
import { entity, installDataApi, type DataApiWorld } from './fixtures/data-api'
import type { QueryNode } from '../../src/types/dataApi'
import type { QueryUIForm } from '../../src/types/schemas'

const seg = (id: string) => entity(id, { series: { modality: 'SEG' } }, ['dicom'])
const ct = (id: string) => entity(id, { series: { modality: 'CT' } }, ['dicom'])
const dataset = (id: string) => entity(id, { dataset: { name: id } })

// ds-n nests ds-sub and ds-seg, a dataset entry that itself matches SEG_ONLY;
// c1 belongs to no dataset.
const world = (): DataApiWorld => ({
  entities: [
    ...['ds-a', 'ds-b', 'ds-n', 'ds-sub'].map(dataset),
    entity('ds-seg', { dataset: { name: 'ds-seg' }, series: { modality: 'SEG' } }),
    ...['a1', 'b1', 'n1', 's1', 'c1'].map(seg),
    ...['a2', 'b2', 'b3', 'n2'].map(ct),
  ],
  contains: {
    'ds-a': ['a1', 'a2'],
    'ds-b': ['b1', 'b2', 'b3'],
    'ds-n': ['n1', 'n2', 'ds-sub', 'ds-seg'],
    'ds-sub': ['s1'],
  },
})

const SEG_ONLY: QueryNode = {
  type: 'filter',
  field: 'metadata.series.modality',
  op: 'eq',
  value: 'SEG',
}

async function openQueryForm(page: Page, uiForm: Partial<QueryUIForm>, dataWorld = world()) {
  const data = defaultMockData()
  data.workflows.push(
    workflow({
      title: 'Finetune',
      workflow_parameters: [
        {
          task_title: 'train',
          env_variable_name: 'INPUT_ENTITY_IDS',
          ui_form: { type: 'query', title: 'Input', description: 'Pick input.', ...uiForm },
        },
      ],
    }),
  )
  data.tasks['Finetune-1'] = [task(6, 'train', 'Finetune-1')]
  const recorder = await openWorkflows(page, { data, routes: (p) => installDataApi(p, dataWorld) })
  return { recorder, form: await openRunForm(page, 'Finetune') }
}

// v-select renders no clickable combobox; open it through its field.
async function pickDataset(page: Page, form: Locator, name: string) {
  await form.locator('.v-select').filter({ hasText: 'Dataset' }).locator('.v-field').click()
  await page.getByRole('option', { name, exact: true }).click()
}

const submittedIds = (recorder: MockRecorder) =>
  recorder.createdRuns.map((r) => r.workflow_parameters![0].ui_form.default)

test.describe('query channel', () => {
  test('a channel without a constraint submits every entity', async ({ page }) => {
    const { form, recorder } = await openQueryForm(page, {})
    await expect(form).toContainText('14 matches')
    await form.getByRole('button', { name: 'Start workflow' }).click()
    await expect.poll(() => recorder.createdRuns).toHaveLength(1)
    expect(JSON.parse(submittedIds(recorder)[0] as string)).toHaveLength(14)
  })

  test('the non-match list follows a dataset change', async ({ page }) => {
    const { form } = await openQueryForm(page, { dataset: true, constraint_query: SEG_ONLY })
    await pickDataset(page, form, 'ds-a')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect(form.getByText('a2', { exact: true })).toBeVisible()

    await pickDataset(page, form, 'ds-b')
    await expect(form).toContainText('2 of 3 entities in this dataset')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect(form.getByText('b2', { exact: true })).toBeVisible()
    await expect(form.getByText('b3', { exact: true })).toBeVisible()
  })

  test('a single pick is dropped when the dataset changes', async ({ page }) => {
    const { form, recorder } = await openQueryForm(page, {
      cardinality: 'single',
      constraint_query: SEG_ONLY,
    })
    await form.getByRole('button', { name: 'Restrict to a dataset' }).click()
    await pickDataset(page, form, 'ds-a')
    await form.getByText('a1', { exact: true }).click()
    await pickDataset(page, form, 'ds-b')
    await expect(form.getByText('b1', { exact: true })).toBeVisible()
    await expect(
      form.getByText('None (train from scratch)').locator('.mdi-check-circle'),
    ).toBeVisible()
    await form.getByRole('button', { name: 'Start workflow' }).click()

    await expect.poll(() => submittedIds(recorder)).toEqual(['[]'])
  })

  test('start waits until a newly picked dataset is checked', async ({ page }) => {
    const { form, recorder } = await openQueryForm(page, { constraint_query: SEG_ONLY })
    await expect(form).toContainText('6 matches')
    const held: Route[] = []
    await page.route('**/data-api/v1/entities/query', (r) => {
      const where = JSON.stringify(r.request().postDataJSON().where)
      if (where.includes('ds-b') && where.includes('SEG')) held.push(r)
      else return r.fallback()
    })
    await form.getByRole('button', { name: 'Restrict to a dataset' }).click()
    await pickDataset(page, form, 'ds-b')
    await expect.poll(() => held.length).toBeGreaterThan(0)
    await form.getByRole('button', { name: 'Start workflow' }).click()
    await expect(form).toContainText('has not been checked against the constraint yet')
    expect(recorder.createdRuns).toHaveLength(0)

    for (const r of held.splice(0)) await r.fallback()
    await expect(form).not.toContainText('has not been checked against the constraint yet')
    await form.getByLabel('Filter out the 2 non-matching entities and continue').check()
    await form.getByRole('button', { name: 'Start workflow' }).click()
    await expect.poll(() => submittedIds(recorder)).toEqual(['["b1"]'])
  })

  test('a late answer for the previous dataset is ignored', async ({ page }) => {
    const { form } = await openQueryForm(page, { dataset: true, constraint_query: SEG_ONLY })
    const held: Route[] = []
    await page.route('**/data-api/v1/entities/query', (r) =>
      JSON.stringify(r.request().postDataJSON().where).includes('ds-a')
        ? held.push(r)
        : r.fallback(),
    )
    await pickDataset(page, form, 'ds-a')
    await expect.poll(() => held.length).toBeGreaterThan(0)
    await pickDataset(page, form, 'ds-b')
    await expect(form).toContainText('2 of 3 entities in this dataset')

    for (const r of held.splice(0)) await r.fallback()
    await page.waitForTimeout(300)
    await expect(form).toContainText('2 of 3 entities in this dataset')
  })

  test('a failed dataset check blocks the start until it is retried', async ({ page }) => {
    const { form, recorder } = await openQueryForm(page, {
      dataset: true,
      constraint_query: SEG_ONLY,
    })
    let fail = true
    await page.route('**/data-api/v1/entities/query', (r) =>
      fail && r.request().postDataJSON().where?.op === 'descendant_of'
        ? r.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"boom"}' })
        : r.fallback(),
    )
    await pickDataset(page, form, 'ds-b')
    await expect(form).toContainText('Could not check this dataset against the constraint.')
    await form.getByRole('button', { name: 'Start workflow' }).click()
    await expect(form).toContainText('has not been checked against the constraint yet')
    expect(recorder.createdRuns).toHaveLength(0)

    fail = false
    await form.getByRole('button', { name: 'Try again' }).click()
    await expect(form).toContainText('2 of 3 entities in this dataset')
  })

  test('sub-dataset entries are neither counted, listed nor submitted', async ({ page }) => {
    const { form, recorder } = await openQueryForm(page, {
      dataset: true,
      constraint_query: SEG_ONLY,
    })
    await pickDataset(page, form, 'ds-n')
    await expect(form).toContainText('1 of 3 entities in this dataset')
    await expect(form).toContainText('2 matches')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect(form.getByText('n2', { exact: true })).toBeVisible()
    await expect(form.getByText('ds-sub', { exact: true })).toHaveCount(0)
    await expect(form.getByText('ds-seg', { exact: true })).toHaveCount(0)
    await form.getByLabel('Filter out the 1 non-matching entities and continue').check()
    await form.getByRole('button', { name: 'Start workflow' }).click()
    await expect.poll(() => submittedIds(recorder)).toEqual(['["n1","s1"]'])
  })

  test('a dataset without a constraint submits only the data in it', async ({ page }) => {
    const { form, recorder } = await openQueryForm(page, { dataset: true })
    const counts: unknown[] = []
    page.on('request', (r) => {
      if (r.url().endsWith('/entities/query') && r.postDataJSON()?.limit === 1) counts.push(r)
    })
    await pickDataset(page, form, 'ds-n')
    await expect(form).toContainText('3 matches')
    await expect(form.getByText('s1', { exact: true })).toBeVisible()
    await expect(form.getByText('ds-sub', { exact: true })).toHaveCount(0)
    // Only the preview's count of hidden dataset entries; the purity check has nothing to do.
    expect(counts).toHaveLength(1)
    await form.getByRole('button', { name: 'Start workflow' }).click()
    await expect.poll(() => submittedIds(recorder)).toEqual(['["n1","s1","n2"]'])
  })

  test('a first page of sub-dataset entries still shows the data and pages on', async ({
    page,
  }) => {
    // The page after the 30 sub-datasets still holds only 18 of the 30 data entities.
    const subs = Array.from({ length: 30 }, (_, i) => `sub-${i}`)
    const data = Array.from({ length: 30 }, (_, i) => `d-${i}`)
    const { form } = await openQueryForm(
      page,
      { dataset: true },
      {
        entities: [dataset('ds-big'), ...subs.map(dataset), ...data.map(ct)],
        contains: { 'ds-big': [...subs, ...data] },
      },
    )
    await pickDataset(page, form, 'ds-big')
    await expect(form).toContainText('30 matches')
    await expect(form.getByText('d-0', { exact: true })).toBeVisible()
    await form.getByText('d-0', { exact: true }).hover()
    await page.mouse.wheel(0, 5000)
    await expect(form.getByText('d-29', { exact: true })).toBeVisible()
  })

  test('a single pick cannot be a dataset entry', async ({ page }) => {
    const { form } = await openQueryForm(page, { cardinality: 'single' })
    await form.getByRole('button', { name: 'Restrict to a dataset' }).click()
    await pickDataset(page, form, 'ds-n')
    await expect(form).toContainText('3 matches')
    await expect(form.getByText('n1', { exact: true })).toBeVisible()
    await expect(form.getByText('ds-sub', { exact: true })).toHaveCount(0)
    await expect(form.getByText('ds-seg', { exact: true })).toHaveCount(0)
  })

  test('the old preview is gone as soon as the dataset changes', async ({ page }) => {
    const { form } = await openQueryForm(page, {
      cardinality: 'single',
      constraint_query: SEG_ONLY,
    })
    await form.getByRole('button', { name: 'Restrict to a dataset' }).click()
    await pickDataset(page, form, 'ds-a')
    await expect(form.getByText('b1', { exact: true })).toHaveCount(0)
    await expect(form.getByText('a1', { exact: true })).toBeVisible()
    await form.locator('.v-select').filter({ hasText: 'Dataset' }).locator('.v-field').click()
    // Read the cards right after the pick, inside the preview's 300 ms debounce,
    // where the old ones used to stay clickable.
    const rowsAfterPick = await page
      .getByRole('option', { name: 'ds-b', exact: true })
      .evaluate((option) => {
        ;(option as HTMLElement).click()
        return new Promise<string[]>((done) =>
          setTimeout(() =>
            done([...document.querySelectorAll('.preview-row__id')].map((e) => e.textContent!)),
          ),
        )
      })
    expect(rowsAfterPick).toEqual([])
    await expect(form.getByText('b1', { exact: true })).toBeVisible()
  })

  test('the filtered-out list follows a dataset change while it loads', async ({ page }) => {
    const { form } = await openQueryForm(page, { dataset: true, constraint_query: SEG_ONLY })
    const held: Route[] = []
    await page.route('**/data-api/v1/entities/query/index', (r) =>
      JSON.stringify(r.request().postDataJSON().where).includes('ds-b')
        ? held.push(r)
        : r.fallback(),
    )
    await pickDataset(page, form, 'ds-b')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect.poll(() => held.length).toBeGreaterThan(0)
    await pickDataset(page, form, 'ds-a')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect(form.getByText('a2', { exact: true })).toBeVisible()

    for (const r of held.splice(0)) await r.fallback()
    await page.waitForTimeout(300)
    await expect(form.getByText('b2', { exact: true })).toHaveCount(0)
    await expect(form.getByText('b3', { exact: true })).toHaveCount(0)
    await expect(form.getByText('a2', { exact: true })).toBeVisible()
  })

  test('a failed load of the filtered-out list says so and can be retried', async ({ page }) => {
    const { form } = await openQueryForm(page, { dataset: true, constraint_query: SEG_ONLY })
    let fail = true
    await page.route('**/data-api/v1/entities/query/index', (r) =>
      fail
        ? r.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"boom"}' })
        : r.fallback(),
    )
    await pickDataset(page, form, 'ds-a')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect(form).toContainText('Could not load the entities that will be filtered out.')
    await expect(form).not.toContainText('No non-matching entities.')

    fail = false
    await form.getByRole('button', { name: 'Try again' }).click()
    await expect(form.getByText('a2', { exact: true })).toBeVisible()
  })

  test('a form reopened while it closes drops the old error and submits nothing unseen', async ({
    page,
  }) => {
    const MR_ONLY: QueryNode = { ...SEG_ONLY, value: 'MR' }
    const { form, recorder } = await openQueryForm(page, {
      required: true,
      constraint_query: MR_ONLY,
    })
    await form.getByRole('button', { name: 'Start workflow' }).click()
    await expect(form).toContainText('matched no entities')

    // Close and reopen within one frame: the field stays mounted and reports nothing.
    const cancel = await form.getByRole('button', { name: 'Cancel' }).elementHandle()
    const start = await card(page, 'Finetune')
      .getByRole('button', { name: 'Start', includeHidden: true })
      .elementHandle()
    await page.evaluate(
      ([c, s]) =>
        new Promise<void>((done) => {
          ;(c as HTMLElement).click()
          requestAnimationFrame(() => {
            ;(s as HTMLElement).click()
            done()
          })
        }),
      [cancel, start],
    )
    await expect(form).not.toContainText('matched no entities')
    await form.getByRole('button', { name: 'Start workflow' }).click()
    await expect(form).toContainText('has no selection yet')
    expect(recorder.createdRuns).toHaveLength(0)
  })

  test('a filtered-out entity names only clauses it provably fails', async ({ page }) => {
    const constraint: QueryNode = {
      type: 'group',
      op: 'and',
      children: [{ type: 'filter', field: 'storage.type', op: 'eq', value: 'dicom' }, SEG_ONLY],
    }
    const { form } = await openQueryForm(page, { dataset: true, constraint_query: constraint })
    await pickDataset(page, form, 'ds-a')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect(form).toContainText('series.modality eq "SEG"')
    await expect(form).not.toContainText('storage.type')
  })

  test('an OR the client cannot settle gives no reason', async ({ page }) => {
    const constraint: QueryNode = {
      type: 'group',
      op: 'or',
      children: [{ type: 'filter', field: 'storage.type', op: 'eq', value: 'nifti' }, SEG_ONLY],
    }
    const { form } = await openQueryForm(page, { dataset: true, constraint_query: constraint })
    await pickDataset(page, form, 'ds-a')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect(form.getByText('a2', { exact: true })).toBeVisible()
    await expect(form).not.toContainText('series.modality eq')
  })

  test('a literal % clause is settled client-side, a matches clause is not', async ({ page }) => {
    const modality = (op: 'contains' | 'matches', value: string): QueryNode => ({
      type: 'filter',
      field: 'metadata.series.modality',
      op,
      value,
    })
    const constraint: QueryNode = {
      type: 'group',
      op: 'and',
      children: [modality('matches', 'C*'), modality('contains', '%')],
    }
    const { form } = await openQueryForm(page, { dataset: true, constraint_query: constraint })
    await pickDataset(page, form, 'ds-a')
    await form.getByRole('button', { name: 'Show', exact: true }).click()
    await expect(form.getByText('series.modality contains "%"')).toHaveCount(2)
    await expect(form).not.toContainText('series.modality matches')
  })

  test('a dataset stored in the form is neither preselected nor a change', async ({ page }) => {
    // Forms stored before selected_dataset_id was dropped still carry it.
    const { form } = await openQueryForm(page, {
      dataset: true,
      constraint_query: SEG_ONLY,
      selected_dataset_id: 'ds-a',
    } as Partial<QueryUIForm>)
    await expect(form).toContainText('Select a dataset to continue.')
    await form.getByRole('button', { name: 'Cancel' }).click()
    await expect(dialog(page)).toHaveCount(0)
  })
})
