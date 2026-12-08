import { expect, type Locator, type Page } from '@playwright/test'
import {
  defaultMockData,
  installMockBackend,
  VIEW_PATH,
  type MockData,
  type Recorded,
} from './mock-backend'

export async function openView(
  page: Page,
  section: 'platforms' | 'extensions' = 'platforms',
  data: MockData = defaultMockData(),
  routes?: (page: Page) => Promise<unknown>,
): Promise<Recorded> {
  const recorded = await installMockBackend(page, data)
  await routes?.(page)
  await page.goto(`${VIEW_PATH}#/${section}`)
  const list = section === 'platforms' ? data.platforms : data.extensions
  if (list.length > 0) await expect(rows(page).first()).toBeVisible()
  return recorded
}

export function rows(page: Page) {
  return page.locator('tbody tr').filter({ has: page.getByTestId('row') })
}

export function row(page: Page, release: string) {
  return page.locator('tbody tr').filter({ has: page.locator(`[data-release="${release}"]`) })
}

export function dialog(page: Page) {
  return page.getByRole('dialog').last()
}

export function notifications(page: Page) {
  return page.getByTestId('notification')
}

export function collectPageErrors(page: Page): string[] {
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(String(error)))
  return errors
}

export async function pressEscapeUntil(page: Page, settled: () => Promise<boolean>) {
  for (let attempt = 0; attempt < 5; attempt++) {
    await page.keyboard.press('Escape')
    const deadline = Date.now() + 1_000
    while (Date.now() < deadline) {
      if (await settled()) return
      await page.waitForTimeout(50)
    }
  }
  throw new Error('Escape never took effect')
}

export async function choose(page: Page, field: Locator, option: string) {
  await field.locator('xpath=ancestor::div[contains(@class, "v-field")][1]').click()
  await page.getByRole('option', { name: option, exact: true }).click()
}
