import { test, expect } from '@playwright/test'
import { chart, defaultMockData, deployment } from './fixtures/mock-backend'
import { choose, dialog, notifications, openView, row, rows } from './fixtures/helpers'

test('lists stable platforms by default and filters by maturity and search', async ({ page }) => {
  await openView(page)
  await expect(rows(page)).toHaveCount(2)
  await expect(row(page, 'kaapana-preview-platform')).toHaveCount(0)

  await choose(page, page.getByRole('combobox', { name: 'Maturity' }), 'All')
  await expect(rows(page)).toHaveCount(3)

  await page.getByRole('textbox', { name: 'Search' }).fill('legacy')
  await expect(rows(page)).toHaveCount(1)
  await page.getByRole('textbox', { name: 'Search' }).fill('nothing-matches')
  await expect(page.getByTestId('empty-state')).toContainText('No platform matches')
  await page.getByRole('button', { name: 'Clear filters' }).click()
  await expect(rows(page)).toHaveCount(3)
})

test('shows status with text and Helm/Kubernetes detail', async ({ page }) => {
  await openView(page)
  const status = row(page, 'kaapana-legacy-platform').getByTestId('status')
  await expect(status).toContainText('Running')
  await expect(status).toContainText('Helm: Deployed · Kubernetes: Running')
  await expect(row(page, 'kaapana-platform-chart').getByTestId('status')).toContainText(
    'Not installed',
  )
})

test('an available platform offers only install, a deployed one only uninstall', async ({
  page,
}) => {
  await openView(page)
  const available = row(page, 'kaapana-platform-chart')
  await expect(available.getByTestId('install')).toBeVisible()
  await expect(available.getByTestId('install-custom')).toBeVisible()
  await expect(available.getByTestId('remove')).toHaveCount(0)
  const deployed = row(page, 'kaapana-legacy-platform')
  await expect(deployed.getByTestId('remove')).toBeVisible()
  await expect(deployed.getByTestId('install')).toHaveCount(0)
})

test('a deployed platform shows no links', async ({ page }) => {
  const data = defaultMockData()
  data.platforms = [
    chart(
      'linked-platform',
      { keywords: ['kaapanaplatform'], links: ['/kaapana-backend', ':11112'] },
      { '0.7.0': [deployment('linked-platform', { links: ['/kaapana-backend', ':11112'] })] },
    ),
  ]
  await openView(page, 'platforms', data)
  await expect(row(page, 'linked-platform').getByRole('link')).toHaveCount(0)
})

test("installing a platform by default uses the server's current settings", async ({ page }) => {
  const recorded = await openView(page)
  const target = row(page, 'kaapana-platform-chart')

  await choose(page, target.getByLabel('Version of kaapana-platform-chart'), '0.7.0')
  await target.getByTestId('install').click()

  const confirm = dialog(page)
  await expect(confirm).toContainText('Install platform kaapana-platform-chart 0.7.0?')
  await expect(confirm).toContainText('settings already configured on this server')
  await confirm.getByRole('button', { name: 'Install platform' }).click()

  await expect.poll(() => recorded.installs.length).toBe(1)
  expect(recorded.installs[0]).toEqual({
    name: 'kaapana-platform-chart',
    version: '0.7.0',
    keywords: ['kaapanaplatform'],
    platforms: 'true',
    blocking: 'true',
  })
  await expect(notifications(page).first()).toContainText(
    'Install of kaapana-platform-chart 0.7.0 started',
  )
})

test('installing a platform with custom settings sends them with the chosen version', async ({
  page,
}) => {
  const recorded = await openView(page)
  const target = row(page, 'kaapana-platform-chart')

  await choose(page, target.getByLabel('Version of kaapana-platform-chart'), '0.7.0')
  await target.getByTestId('install-custom').click()

  const form = dialog(page)
  await expect(form).toContainText('Install kaapana-platform-chart 0.7.0')
  await form
    .getByRole('textbox', { name: 'FQDN of the server (hostname)' })
    .fill('kaapana.example.com')
  await form.getByRole('checkbox', { name: 'Separate traefik (include_reverse_proxy)' }).check()
  await form.getByTestId('params-submit').click()

  await expect.poll(() => recorded.installs.length).toBe(1)
  expect(recorded.installs[0]).toEqual({
    name: 'kaapana-platform-chart',
    version: '0.7.0',
    keywords: ['kaapanaplatform'],
    platforms: 'true',
    blocking: 'true',
    extension_params: { hostname: 'kaapana.example.com', include_reverse_proxy: true },
  })
  await expect(notifications(page).first()).toContainText(
    'Install of kaapana-platform-chart 0.7.0 started',
  )
})

test('custom settings send only the fields that were changed', async ({ page }) => {
  const recorded = await openView(page)
  await row(page, 'kaapana-platform-chart').getByTestId('install-custom').click()

  const form = dialog(page)
  await expect(form.getByTestId('changed-only-note')).toContainText(
    'Only the fields you change are sent',
  )
  await form
    .getByRole('textbox', { name: 'FQDN of the server (hostname)' })
    .fill('kaapana.example.com')
  await form.getByTestId('params-submit').click()

  await expect.poll(() => recorded.installs.length).toBe(1)
  expect((recorded.installs[0] as { extension_params: unknown }).extension_params).toEqual({
    hostname: 'kaapana.example.com',
  })
})

test('the chosen version survives the 5 second refresh', async ({ page }) => {
  await openView(page)
  const target = row(page, 'kaapana-platform-chart')
  await choose(page, target.getByLabel('Version of kaapana-platform-chart'), '0.7.0')
  await page.waitForResponse((r) => r.url().endsWith('/kube-helm-api/platforms'), {
    timeout: 10_000,
  })
  await expect(target.locator('.v-select__selection')).toHaveText('0.7.0')
})

test('installing a platform without parameters asks first', async ({ page }) => {
  const data = defaultMockData()
  data.platforms = [chart('plain-platform', { keywords: ['kaapanaplatform'] })]
  const recorded = await openView(page, 'platforms', data)

  await row(page, 'plain-platform').getByTestId('install').click()
  const confirm = dialog(page)
  await expect(confirm).toContainText('Install platform plain-platform 0.7.0?')
  await expect(confirm.getByRole('button', { name: 'Cancel' })).toBeFocused()
  await confirm.getByRole('button', { name: 'Install platform' }).click()
  await expect.poll(() => recorded.installs.length).toBe(1)
})

test('uninstalling a platform confirms and sends its namespace', async ({ page }) => {
  const recorded = await openView(page)
  await row(page, 'kaapana-legacy-platform').getByTestId('remove').click()

  const confirm = dialog(page)
  await expect(confirm).toContainText('Uninstall platform kaapana-legacy-platform?')
  await expect(confirm).toContainText('from namespace legacy')
  await confirm.getByRole('button', { name: 'Uninstall platform' }).click()

  await expect.poll(() => recorded.deletes.length).toBe(1)
  expect(recorded.deletes[0]).toEqual({
    release_name: 'kaapana-legacy-platform',
    release_version: '0.6.0',
    helm_command_addons: '',
    helm_namespace: 'legacy',
    platforms: true,
  })
})

test('a stuck platform offers a force uninstall without hooks', async ({ page }) => {
  const data = defaultMockData()
  data.platforms = [
    chart(
      'stuck-platform',
      {},
      { '0.7.0': [deployment('stuck-platform', { ready: false, kube_status: ['Pending'] })] },
    ),
  ]
  const recorded = await openView(page, 'platforms', data)
  const target = row(page, 'stuck-platform')
  await expect(target.getByTestId('status')).toContainText('Starting')

  await expect(target.getByTestId('remove')).toHaveCount(0)
  await target.getByTestId('pending').click()
  await page.getByTestId('force-remove').click()
  await expect(dialog(page)).toContainText('Helm hooks are skipped')
  await dialog(page).getByTestId('confirm').click()
  await expect.poll(() => recorded.deletes.length).toBe(1)
  expect((recorded.deletes[0] as { helm_command_addons: string }).helm_command_addons).toBe(
    '--no-hooks',
  )
})

test('a failed install is reported with details on demand', async ({ page }) => {
  const data = defaultMockData()
  data.platforms = [chart('plain-platform')]
  await openView(page, 'platforms', data, (p) =>
    p.route('**/kube-helm-api/helm-install-chart', (route) =>
      route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'helm failed' }),
      }),
    ),
  )
  await row(page, 'plain-platform').getByTestId('install').click()
  await dialog(page).getByTestId('confirm').click()

  const toast = notifications(page).filter({ hasText: 'Could not install plain-platform 0.7.0' })
  await expect(toast).toContainText('helm failed')
  await toast.click()
  const details = page.getByTestId('failure-details')
  await expect(details).toContainText('Status: 500')
  await expect(details.getByRole('button', { name: 'Copy details' })).toBeVisible()
})

test('a failed list load shows an inline error with retry', async ({ page }) => {
  await openView(page, 'platforms', { ...defaultMockData(), platforms: [] }, (p) =>
    p.route('**/kube-helm-api/platforms', (route) =>
      route.fulfill({ status: 503, body: 'unavailable' }),
    ),
  )
  const alert = page.getByTestId('load-error')
  await expect(alert).toContainText('Could not load the platforms')
  await expect(alert.getByRole('button', { name: 'Retry' })).toBeVisible()
  await expect(page.getByTestId('empty-state')).toContainText('could not be loaded')
})

test('an empty platform list explains itself', async ({ page }) => {
  await openView(page, 'platforms', { ...defaultMockData(), platforms: [] })
  await expect(page.getByTestId('empty-state')).toContainText('no platform charts')
})

test("checking the registry by default asks nothing and checks this platform's own registry", async ({
  page,
}) => {
  const recorded = await openView(page)
  await page.getByTestId('open-registry').click()
  const dlg = dialog(page)

  await dlg.getByTestId('registry-submit').click()

  await expect(dlg.getByTestId('registry-versions')).toContainText('2 versions found')
  const query = recorded.registryQueries[0]
  expect(query.get('platform_name')).toBe('kaapana-admin-chart')
  expect(query.has('container_registry_url')).toBe(false)
  expect(query.has('encoded_auth')).toBe(false)
})

test('checking a different registry lists the versions and sends the credentials encoded', async ({
  page,
}) => {
  const recorded = await openView(page)
  await page.getByTestId('open-registry').click()
  const form = dialog(page)
  await form.getByTestId('registry-advanced-toggle').click()

  await form.getByTestId('registry-submit').click()
  await expect(form).toContainText('Enter the registry address')

  await form.getByRole('textbox', { name: 'Registry address' }).fill('registry.example.com/kaapana')
  await form.getByRole('textbox', { name: 'Username' }).fill('user')
  await form.getByRole('textbox', { name: 'Password or token' }).fill('sécret€')
  await form.getByTestId('registry-submit').click()

  await expect(form.getByTestId('registry-versions')).toContainText('2 versions found')
  const query = recorded.registryQueries[0]
  expect(query.get('container_registry_url')).toBe('registry.example.com/kaapana')
  expect(query.get('platform_name')).toBe('kaapana-admin-chart')
  expect(Buffer.from(query.get('encoded_auth')!, 'base64').toString('utf8')).toBe('user:sécret€')
  expect(query.has('auth_url')).toBe(false)
})

test('closing an edited registry form asks before discarding', async ({ page }) => {
  await openView(page)
  await page.getByTestId('open-registry').click()
  await dialog(page).getByTestId('registry-advanced-toggle').click()
  await dialog(page).getByRole('textbox', { name: 'Registry address' }).fill('registry.example.com')
  await dialog(page).getByRole('button', { name: 'Cancel' }).click()

  const discard = dialog(page)
  await expect(discard).toContainText('Discard your changes?')
  await expect(discard.getByRole('button', { name: 'Keep editing' })).toBeFocused()
  await discard.getByRole('button', { name: 'Keep editing' }).click()
  await expect(page.getByTestId('registry-dialog')).toBeVisible()
  await expect(
    page.getByTestId('registry-dialog').getByRole('textbox', { name: 'Registry address' }),
  ).toHaveValue('registry.example.com')
})
