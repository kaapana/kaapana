import { test, expect } from '@playwright/test'
import { defaultMockData } from './fixtures/mock-backend'
import { openView } from './fixtures/helpers'

test('shows the signed-in user and logs out through oauth2-proxy', async ({ page }) => {
  await openView(page)
  await page.getByTestId('account-menu').click()
  await expect(page.getByTestId('username')).toHaveText('kaapana')

  const navigation = page.waitForRequest((r) => r.url().includes('/oauth2/sign_out'))
  await page.route('**/oauth2/sign_out**', (route) =>
    route.fulfill({ status: 200, body: 'signed out' }),
  )
  await page.getByTestId('logout').click()
  const request = await navigation
  expect(new URL(request.url()).searchParams.get('rd')).toBe(
    '/auth/realms/kaapana/protocol/openid-connect/logout',
  )
})

test('hides the account menu when userinfo is unavailable', async ({ page }) => {
  const data = defaultMockData()
  data.user = null
  await openView(page, 'platforms', data)
  await expect(page.getByTestId('account-menu')).toHaveCount(0)
})

test('an expired session shows a reload prompt instead of failing silently', async ({ page }) => {
  await openView(page)
  await page.route('**/kube-helm-api/platforms', (route) =>
    route.fulfill({ status: 200, contentType: 'text/html', body: '<html>login</html>' }),
  )
  await expect(page.getByTestId('session-expired')).toBeVisible({ timeout: 10_000 })
  await expect(
    page.getByTestId('session-expired').getByRole('button', { name: 'Reload' }),
  ).toBeVisible()
})

test('a 401 from kube-helm shows the reload prompt', async ({ page }) => {
  await openView(page)
  await page.route('**/kube-helm-api/platforms', (route) =>
    route.fulfill({ status: 401, body: '' }),
  )
  await expect(page.getByTestId('session-expired')).toBeVisible({ timeout: 10_000 })
})

test('dark mode follows and writes the shared settings', async ({ page }) => {
  await page.addInitScript(() => {
    if (!sessionStorage.getItem('seeded')) {
      localStorage.setItem('settings', JSON.stringify({ darkMode: true, other: 1 }))
      sessionStorage.setItem('seeded', '1')
    }
  })
  await openView(page)
  await expect(page.locator('.v-application')).toHaveClass(/v-theme--kaapanaThemeDark/)

  await page.getByTestId('account-menu').click()
  await page.getByLabel('Dark mode').click()
  await expect(page.locator('.v-application')).toHaveClass(/v-theme--kaapanaThemeLight/)
  const stored = await page.evaluate(() => JSON.parse(localStorage.getItem('settings') ?? '{}'))
  expect(stored).toEqual({ darkMode: false, other: 1 })
})
