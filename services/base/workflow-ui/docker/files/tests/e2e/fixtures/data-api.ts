import type { Page } from '@playwright/test'
import type { DataEntity, QueryNode, QueryResponse } from '../../../src/types/dataApi'

// An in-memory data-api for the query-channel field: entities, `contains`
// links, and an evaluator for the operators the field sends. Anything else
// throws, so a test notices a new operator instead of passing on a guess.

export interface DataApiWorld {
  entities: DataEntity[]
  /** `contains` links: dataset id -> member ids. */
  contains: Record<string, string[]>
}

export function entity(
  id: string,
  metadata: Record<string, Record<string, unknown>>,
  storage: string[] = [],
): DataEntity {
  return {
    id,
    storage_coordinates: storage.map((type) => ({ type })),
    metadata: Object.entries(metadata).map(([key, data]) => ({ key, data, artifacts: [] })),
  }
}

function descendants(world: DataApiWorld, root: string, out = new Set<string>()) {
  for (const id of world.contains[root] ?? []) {
    out.add(id)
    descendants(world, id, out)
  }
  return out
}

function matches(world: DataApiWorld, e: DataEntity, node: QueryNode | null): boolean {
  if (!node) return true
  if (node.type === 'group') {
    const results = node.children.map((c) => matches(world, e, c))
    if (!results.length) return true
    return node.op === 'and' ? results.every(Boolean) : results.some(Boolean)
  }
  const value = node.value as { entity_id: string } & string & string[]
  if (node.op === 'descendant_of') return descendants(world, value.entity_id).has(e.id)
  const [root, key, ...path] = node.field.split('.')
  if (node.op === 'has_key') return e.metadata.some((m) => m.key === key)
  if (root === 'id' && node.op === 'eq') return e.id === value
  if (root === 'id' && node.op === 'in') return value.includes(e.id)
  if (root === 'storage' && node.op === 'eq') {
    return e.storage_coordinates.some((s) => s.type === value)
  }
  if (root === 'metadata') {
    const entry = e.metadata.find((m) => m.key === key)
    let actual: unknown = entry?.data
    for (const segment of path) actual = (actual as Record<string, unknown> | undefined)?.[segment]
    if (node.op === 'eq') return entry !== undefined && actual === value
    if (node.op === 'contains') return typeof actual === 'string' && actual.includes(value)
    // Whole-text pattern with `*`; the `\` escapes are not mocked.
    if (node.op === 'matches' && !value.includes('\\')) {
      const parts = value.split('*').map((p) => p.replace(/[.+?^${}()|[\]]/g, '\\$&'))
      return typeof actual === 'string' && new RegExp(`^${parts.join('.*')}$`, 's').test(actual)
    }
  }
  throw new Error(`data-api mock: ${node.field} ${node.op} is not mocked`)
}

/** Serve /data-api from `world`; later page.route calls override it. */
export async function installDataApi(page: Page, world: DataApiWorld) {
  const select = (where: QueryNode | null) => world.entities.filter((e) => matches(world, e, where))
  await page.route('**/data-api/v1/entities/query', (r) => {
    const { where, limit, cursor } = r.request().postDataJSON()
    const hits = select(where)
    // Pages in world order; the cursor is the offset of the next page.
    const start = Number(cursor ?? 0)
    const body: QueryResponse = {
      results: hits.slice(start, start + limit),
      total_count: hits.length,
      next_cursor: start + limit < hits.length ? String(start + limit) : null,
    }
    return r.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
  })
  await page.route('**/data-api/v1/entities/query/index', (r) => {
    const hits = select(r.request().postDataJSON().where)
    const body = { items: hits.map((e) => e.id), total_count: hits.length, next_cursor: null }
    return r.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
  })
  await page.route('**/data-api/v1/metadata/keys/*', (r) =>
    r.fulfill({ status: 404, contentType: 'application/json', body: '{"detail":"not found"}' }),
  )
}
