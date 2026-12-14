import { test, expect } from '@playwright/test'
import { dialog, openView, pressEscapeUntil, row } from './fixtures/helpers'

test('the platform typeface and theme roles are in effect', async ({ page }) => {
  await openView(page, 'extensions')
  const font = await page.evaluate(() => getComputedStyle(document.body).fontFamily)
  expect(font).toContain('Roboto')
  const loaded = await page.evaluate(async () => {
    await document.fonts.ready
    return document.fonts.check('400 16px Roboto')
  })
  expect(loaded).toBe(true)

  await expect(row(page, 'jupyterlab-chart-abcde').locator('.mdi-check-circle')).toHaveCSS(
    'color',
    'rgb(46, 125, 50)',
  )
  await expect(row(page, 'broken-workflow').locator('.mdi-alert-circle')).toHaveCSS(
    'color',
    'rgb(198, 40, 40)',
  )
})

test('the view stays within a readable width on a wide display', async ({ page }) => {
  await page.setViewportSize({ width: 2560, height: 1200 })
  await openView(page)
  // v-main reserves the drawer's width as its own left padding rather than
  // shrinking its box, so the content frame is the padded-in rect, not .v-main
  // itself.
  const content = await page.locator('.v-main').evaluate((main) => {
    const rect = main.getBoundingClientRect()
    const style = getComputedStyle(main)
    const left = rect.left + parseFloat(style.paddingLeft)
    const right = rect.right - parseFloat(style.paddingRight)
    return { left, right }
  })
  const box = (await page.locator('.v-main .v-container').boundingBox())!
  expect(box.width).toBeLessThanOrEqual(1600)
  const leftGap = box.x - content.left
  const rightGap = content.right - (box.x + box.width)
  expect(Math.abs(leftGap - rightGap)).toBeLessThan(2)
})

for (const section of ['platforms', 'extensions'] as const) {
  test(`the ${section} page has at most one filled primary action`, async ({ page }) => {
    await openView(page, section)
    expect(await page.locator('.v-main .v-btn.bg-primary').count()).toBeLessThanOrEqual(1)
  })
}

test('a destructive confirmation focuses Cancel and uses the error colour', async ({ page }) => {
  await openView(page)
  await row(page, 'kaapana-legacy-platform').getByTestId('remove').click()
  const confirm = dialog(page)
  await expect(confirm.getByRole('button', { name: 'Cancel' })).toBeFocused()
  await expect(confirm.getByRole('button', { name: 'Uninstall platform' })).toHaveClass(
    /text-error/,
  )
})

test('a dismissed confirmation returns focus to its button', async ({ page }) => {
  await openView(page)
  const remove = row(page, 'kaapana-legacy-platform').getByTestId('remove')
  await remove.focus()
  await page.keyboard.press('Enter')
  await expect(dialog(page).getByRole('button', { name: 'Cancel' })).toBeFocused()
  await pressEscapeUntil(page, async () => (await page.getByRole('dialog').count()) === 0)
  await expect(remove).toBeFocused()
})

test('dialogs use the standard widths', async ({ page }) => {
  await openView(page)
  await page.getByTestId('open-registry').click()
  const form = (await page.locator('.v-overlay__content').last().boundingBox())!
  expect(form.width).toBeLessThanOrEqual(600)
})

test('icon-only controls have accessible names', async ({ page }) => {
  await openView(page, 'extensions')
  await expect(page.getByRole('button', { name: 'Account' })).toBeVisible()
  await expect(
    row(page, 'jupyterlab-chart').getByRole('link', {
      name: 'Documentation for jupyterlab-chart (opens in a new tab)',
    }),
  ).toBeVisible()
})
