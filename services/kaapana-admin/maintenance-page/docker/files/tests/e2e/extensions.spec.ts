import { test, expect } from '@playwright/test'
import { dialog, notifications, openView, row, rows } from './fixtures/helpers'

test('lists stable extensions by default and filters from the column headers', async ({ page }) => {
  await openView(page, 'extensions')
  await expect(page.getByRole('heading', { name: 'Applications and workflows' })).toBeVisible()
  await expect(rows(page)).toHaveCount(4)
  await expect(row(page, 'radiomics-workflow')).toHaveCount(0)
  await expect(page.getByTestId('summary')).toHaveText(
    '4 of 5 extensions match the current filters',
  )

  await page.getByTestId('filter-maturity').click()
  await page.getByRole('checkbox', { name: 'Experimental' }).check()
  await page.keyboard.press('Escape')
  await expect(rows(page)).toHaveCount(5)
  await expect(page.getByTestId('summary')).toHaveText('5 extensions available')

  await page.getByTestId('filter-hardware').click()
  await page.getByRole('checkbox', { name: 'GPU' }).uncheck()
  await page.keyboard.press('Escape')
  await expect(rows(page)).toHaveCount(4)
  await expect(row(page, 'total-segmentator-workflow')).toHaveCount(0)

  await page.getByRole('textbox', { name: 'Search' }).fill('nothing-matches')
  await expect(page.getByTestId('empty-state')).toContainText('No extension matches')
  await page.getByRole('button', { name: 'Clear filters' }).click()
  await expect(rows(page)).toHaveCount(4)
})

test('shows the same columns as the platform extensions view', async ({ page }) => {
  await openView(page, 'extensions')
  const headers = page.locator('thead th')
  for (const title of [
    'Type',
    'Name',
    'Version',
    'Maturity',
    'Hardware requirement',
    'Action',
    'Ready',
    'Links',
  ]) {
    await expect(headers.filter({ hasText: title }).first()).toBeVisible()
  }
})

test('a launched instance shows its display name, link and a delete action', async ({ page }) => {
  await openView(page, 'extensions')
  const instance = row(page, 'jupyterlab-chart-abcde')
  await expect(instance).toContainText('my-notebook')
  await expect(instance.getByRole('link', { name: /Open my-notebook/ })).toBeVisible()
  await expect(instance.getByTestId('remove')).toHaveText('Delete')
  await expect(row(page, 'jupyterlab-chart').getByTestId('install')).toHaveText('Launch')
  await expect(row(page, 'jupyterlab-chart').getByTestId('remove')).toHaveCount(0)
})

test('launching with parameters requires every field', async ({ page }) => {
  const recorded = await openView(page, 'extensions')
  await row(page, 'jupyterlab-chart').getByTestId('install').click()

  const form = dialog(page)
  const field = form.getByRole('textbox', { name: 'Display name (display_name)' })
  await expect(field).toHaveValue('-')
  await field.fill('')
  await form.getByTestId('params-submit').click()
  await expect(form).toContainText('Enter a value for Display name (display_name).')
  expect(recorded.installs).toHaveLength(0)

  await field.fill('lab')
  await form.getByTestId('params-submit').click()
  await expect.poll(() => recorded.installs.length).toBe(1)
  expect(recorded.installs[0]).toEqual({
    name: 'jupyterlab-chart',
    version: '0.7.0',
    keywords: ['kaapanaapplication', 'kaapanamultiinstallable'],
    extension_params: { display_name: 'lab' },
  })
})

test('installing an extension without parameters starts right away', async ({ page }) => {
  const recorded = await openView(page, 'extensions')
  await row(page, 'total-segmentator-workflow').getByTestId('install').click()
  await expect.poll(() => recorded.installs.length).toBe(1)
  expect(recorded.installs[0]).toEqual({
    name: 'total-segmentator-workflow',
    version: '0.7.0',
    keywords: ['kaapanaworkflow'],
  })
})

test('uninstalling an extension confirms and does not send platform fields', async ({ page }) => {
  const recorded = await openView(page, 'extensions')
  await row(page, 'broken-workflow').getByTestId('remove').click()
  await expect(dialog(page)).toContainText('Uninstall extension broken-workflow?')
  await dialog(page).getByRole('button', { name: 'Uninstall extension' }).click()
  await expect.poll(() => recorded.deletes.length).toBe(1)
  expect(recorded.deletes[0]).toEqual({
    release_name: 'broken-workflow',
    release_version: '0.7.0',
    helm_command_addons: '',
  })
})

test('failed and pending extensions show their state and a pending menu', async ({ page }) => {
  await openView(page, 'extensions')
  await expect(row(page, 'broken-workflow').getByTestId('status')).toContainText('Not ready')
  await expect(row(page, 'jupyterlab-chart-abcde').getByTestId('status')).toContainText('Ready')
  await expect(row(page, 'total-segmentator-workflow').getByTestId('status')).toContainText(
    'Not installed',
  )

  await page.getByTestId('filter-maturity').click()
  await page.getByRole('checkbox', { name: 'Experimental' }).check()
  await page.keyboard.press('Escape')
  const pending = row(page, 'radiomics-workflow')
  await expect(pending.getByRole('progressbar', { name: 'Installation in progress' })).toBeVisible()
  await pending.getByTestId('pending').click()
  await expect(page.getByText('Stuck in Pending?')).toBeVisible()
  await expect(page.getByTestId('force-remove')).toHaveText('Force uninstall')
})

test('download latest extensions asks first, then starts the download', async ({ page }) => {
  const recorded = await openView(page, 'extensions')
  await page.getByTestId('update-extensions').click()
  const confirm = dialog(page)
  await expect(confirm).toContainText('Download the latest extensions?')
  await confirm.getByRole('button', { name: 'Download' }).click()
  await expect(notifications(page).first()).toContainText('Download started')
  expect(recorded.updates).toBe(1)
})

test('uploading a container image imports it', async ({ page }) => {
  const recorded = await openView(page, 'extensions')
  await expect(page.getByText('Upload an extension')).toBeVisible()
  await page
    .getByTestId('extension-upload')
    .locator('input[type="file"]')
    .setInputFiles({
      name: 'my-image.tar',
      mimeType: 'application/x-tar',
      buffer: Buffer.from('image'),
    })
  await expect.poll(() => recorded.imports).toEqual(['my-image.tar'])
  await expect(notifications(page).first()).toContainText('Container imported')
  expect(recorded.uploads).toBeGreaterThan(0)
})
