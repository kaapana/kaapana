import { test, expect, type Page } from '@playwright/test'
import { openRunForm, openRuns, openWorkflows } from './fixtures/helpers'
import {
  defaultMockData,
  installMockBackend,
  PROJECT,
  task,
  workflow,
  WORKFLOWS_PATH,
} from './fixtures/mock-backend'
import { entity, installDataApi } from './fixtures/data-api'

const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
  'base64',
)
const THUMBNAIL = '/data-api/v1/entities/scan/metadata/series/artifacts/thumb?disposition=inline'

// Opens a query channel (dataset picker, preview with a thumbnail), picks a
// dataset and starts the run, which resolves the selection: every data-api use.
async function runQueryChannel(page: Page, path: string) {
  const data = defaultMockData()
  data.workflows.push(
    workflow({
      title: 'Finetune',
      workflow_parameters: [
        {
          task_title: 'train',
          env_variable_name: 'INPUT_ENTITY_IDS',
          ui_form: { type: 'query', title: 'Input', description: 'Pick input.', dataset: true },
        },
      ],
    }),
  )
  data.tasks['Finetune-1'] = [task(6, 'train', 'Finetune-1')]
  const recorder = await installMockBackend(page, data)
  await installDataApi(page, {
    entities: [
      entity('ds-a', { dataset: { name: 'ds-a' } }),
      {
        id: 'scan',
        metadata: [
          {
            key: 'series',
            data: { modality: 'CT' },
            artifacts: [{ id: 'thumb', content_type: 'image/png' }],
          },
        ],
      },
    ],
    contains: { 'ds-a': ['scan'] },
  })
  await page.route(/\/data-api\/v1\/entities\/[^/]+\/metadata\/[^/]+\/artifacts\//, (r) =>
    r.fulfill({ contentType: 'image/png', body: PNG }),
  )
  // Matched anywhere in the path, so a call that skips the prefix is caught too.
  const dataApiPaths: string[] = []
  page.on('request', (r) => {
    const { pathname } = new URL(r.url())
    if (/\/data-api\//.test(pathname)) dataApiPaths.push(pathname)
  })
  await page.goto(path)
  const form = await openRunForm(page, 'Finetune')
  const thumbnail = form.locator('.preview-row__thumb img')
  await form.locator('.v-select').filter({ hasText: 'Dataset' }).locator('.v-field').click()
  await page.getByRole('option', { name: 'ds-a', exact: true }).click()
  await expect(form.getByText('scan', { exact: true })).toBeVisible()
  await form.getByRole('button', { name: 'Start workflow' }).click()
  await expect.poll(() => recorder.createdRuns).toHaveLength(1)
  return { dataApiPaths, thumbnail }
}

// The shell serves the view under /project/<short_id>/; every call to a
// project-scoped backend must carry that prefix, or the gateway cannot inject
// the Project header and the backend answers 400.
test.describe('project scope', () => {
  test('workflow-api and kaapana-backend calls carry the project prefix', async ({ page }) => {
    const urls: string[] = []
    page.on('request', (r) => {
      if (/\/(workflow-api|kaapana-backend)\//.test(r.url())) urls.push(new URL(r.url()).pathname)
    })
    await openWorkflows(page)
    await openRunForm(page, 'Segmentation')
    await openRuns(page)

    expect(urls.length).toBeGreaterThan(0)
    for (const url of urls)
      expect(url).toMatch(new RegExp(`^/project/${PROJECT}/(workflow-api|kaapana-backend)/`))
    expect(urls).toContain(`/project/${PROJECT}/kaapana-backend/client/datasets`)
  })

  test('the router resolves its routes under the project prefix', async ({ page }) => {
    await openRuns(page)
    await expect(page).toHaveURL(new RegExp(`/project/${PROJECT}/workflow-ui/runs$`))
  })

  test('data-api calls and thumbnails carry the project prefix', async ({ page }) => {
    const { dataApiPaths, thumbnail } = await runQueryChannel(page, WORKFLOWS_PATH)

    await expect(thumbnail).toHaveAttribute('src', `/project/${PROJECT}${THUMBNAIL}`)
    expect(dataApiPaths).toContain(`/project/${PROJECT}/data-api/v1/entities/query/index`)
    expect(dataApiPaths.filter((p) => !p.startsWith(`/project/${PROJECT}/data-api/`))).toEqual([])
  })

  test('served without a project, data-api calls and thumbnails stay unprefixed', async ({
    page,
  }) => {
    const { dataApiPaths, thumbnail } = await runQueryChannel(page, '/workflow-ui/workflows')

    await expect(thumbnail).toHaveAttribute('src', THUMBNAIL)
    expect(dataApiPaths).toContain('/data-api/v1/entities/query/index')
    expect(dataApiPaths.filter((p) => !p.startsWith('/data-api/'))).toEqual([])
  })
})
