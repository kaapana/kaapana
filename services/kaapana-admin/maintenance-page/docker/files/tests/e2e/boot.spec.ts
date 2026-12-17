import { test, expect } from '@playwright/test'
import { defaultMockData, installMockBackend, VIEW_PATH } from './fixtures/mock-backend'
import { collectPageErrors, openView, rows } from './fixtures/helpers'

test('the root and unknown routes land on the platforms', async ({ page }) => {
  await installMockBackend(page)
  await page.goto(VIEW_PATH)
  await expect(page).toHaveURL(/\/maintenance\/#\/platforms$/)

  await page.goto(`${VIEW_PATH}#/does-not-exist`)
  await expect(page).toHaveURL(/\/maintenance\/#\/platforms$/)
})

test('renders without errors and shows the platform name and version', async ({ page }) => {
  const errors = collectPageErrors(page)
  await openView(page)

  await expect(page.getByTestId('app-title')).toHaveText('Kaapana platform')
  await expect(page.getByTestId('footer')).toContainText('Version: 0.7.0')
  await expect(page).toHaveTitle('Platforms · Kaapana Maintenance')
  expect(errors).toEqual([])
})

test('loads the common data from its own path, not from the platform', async ({ page }) => {
  const requested: string[] = []
  page.on('request', (r) => requested.push(new URL(r.url()).pathname))
  await openView(page)

  expect(requested).toContain('/maintenance/jsons/commonData.json')
  expect(requested).not.toContain('/jsons/commonData.json')
})

test('still works when the common data is missing', async ({ page }) => {
  const data = defaultMockData()
  data.commonData = null
  await openView(page, 'platforms', data)

  await expect(page.getByTestId('app-title')).toHaveText('Kaapana')
  await expect(rows(page)).toHaveCount(2)
})

test('the nav drawer switches between platforms and extensions', async ({ page }) => {
  await openView(page)

  await page.getByRole('link', { name: 'Extensions' }).click()
  await expect(page).toHaveURL(/#\/extensions$/)
  await expect(page.getByRole('heading', { name: 'Applications and workflows' })).toBeVisible()

  await page.getByRole('link', { name: 'Platforms' }).click()
  await expect(page.getByRole('heading', { name: 'Platforms' })).toBeVisible()
})

test('uses no platform service: only kube-helm, oauth2 and its own files', async ({ page }) => {
  const paths: string[] = []
  page.on('request', (r) => {
    const url = new URL(r.url())
    if (url.host === new URL(page.url() || 'http://localhost:4315').host) paths.push(url.pathname)
  })
  await openView(page)
  await page.getByRole('link', { name: 'Extensions' }).click()
  await expect(rows(page).first()).toBeVisible()

  const foreign = paths.filter(
    (p) =>
      !p.startsWith('/maintenance/') &&
      !p.startsWith('/kube-helm-api/') &&
      !p.startsWith('/oauth2/'),
  )
  expect(foreign).toEqual([])
})
