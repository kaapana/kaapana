import { test, expect } from '@playwright/test'
import { choose, dialog, notifications, openView, row, rows } from './fixtures/helpers'

test('lists applications and workflows with all filters on', async ({ page }) => {
  await openView(page, 'extensions')
  await expect(rows(page)).toHaveCount(5)

  await choose(page, page.getByRole('combobox', { name: 'Hardware' }), 'CPU')
  await page.keyboard.press('Escape')
  await expect(rows(page)).toHaveCount(1)
  await expect(row(page, 'total-segmentator-workflow')).toHaveCount(1)
})

test('a launched instance shows its display name, link and a delete action', async ({ page }) => {
  await openView(page, 'extensions')
  const instance = row(page, 'jupyterlab-chart-abcde')
  await expect(instance).toContainText('my-notebook')
  await expect(instance.getByRole('link', { name: /Open my-notebook/ })).toBeVisible()
  await expect(instance.getByTestId('remove')).toHaveText('Delete')
  await expect(row(page, 'jupyterlab-chart').getByTestId('install')).toHaveText('Launch')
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

test('failed and starting extensions are labelled', async ({ page }) => {
  await openView(page, 'extensions')
  await expect(row(page, 'broken-workflow').getByTestId('status')).toContainText('Failed')
  await expect(row(page, 'radiomics-workflow').getByTestId('status')).toContainText('Starting')
  await expect(row(page, 'radiomics-workflow').getByTestId('force-remove')).toBeVisible()
})

test('update from registry starts the download and reports it', async ({ page }) => {
  const recorded = await openView(page, 'extensions')
  await page.getByTestId('update-extensions').click()
  await expect(notifications(page).first()).toContainText('Extension update started')
  expect(recorded.updates).toBe(1)
})
