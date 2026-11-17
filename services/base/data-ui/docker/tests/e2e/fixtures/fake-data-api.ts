import { expect, type Page, type WebSocketRoute } from '@playwright/test'
import type {
  DataEntity,
  EntityIndexSnapshot,
  EntityLink,
  EventMessage,
  PaginatedResult,
  QueryNode,
  QueryResponse,
} from '../../../src/types/domain'
import { installMockBackend } from './mock-backend'

export interface ApiCall {
  method: string
  /** Path below `/data-api/v1`, e.g. `/entities/query`. */
  path: string
  params: URLSearchParams
  body: {
    where?: QueryNode | null
    cursor?: string | null
    limit?: number
    target_id?: string
  } | null
}

export interface Gate {
  /** Number of requests held so far. */
  held(): number
  /** Sends the held answers (and lets every later match through) and resolves once they are sent. */
  release(): Promise<void>
}

export interface FakeOptions {
  /** Broadcast link and entity events after each change, as the data-api does; false = socket down. */
  echo?: boolean
  /** Largest page the server returns, whatever limit is asked for. */
  maxPageSize?: number
}

interface Row {
  id: string
  dataset?: string
}

interface HeldRequests {
  match: (call: ApiCall) => boolean
  open: Promise<void>
  sent: Promise<void>[]
  count: number
  error?: { status: number; detail: string }
}

class HttpError extends Error {
  constructor(
    readonly status: number,
    detail: string,
  ) {
    super(detail)
  }
}

export function directChildren(parentId: string): QueryNode {
  return {
    type: 'filter',
    field: 'links',
    op: 'has_incoming_link',
    value: { entity_id: parentId, link_type: 'contains' },
  }
}

export function sameWhere(call: ApiCall, where: QueryNode | null): boolean {
  return JSON.stringify(call.body?.where ?? null) === JSON.stringify(where)
}

/**
 * Stateful in-memory data-api for the entity, tree and link routes, layered over
 * `installMockBackend` (metadata routes fall through to it). A request is answered
 * from the state at its arrival, like a server transaction; a hold only delays it.
 */
export async function installFakeDataApi(
  page: Page,
  { echo = true, maxPageSize = Infinity }: FakeOptions = {},
) {
  await installMockBackend(page)
  // Counts the view's requests, so `settled()` knows when all answers have landed.
  await page.addInitScript(() => {
    const xhr = { sent: 0, done: 0 }
    ;(window as unknown as { __xhr: typeof xhr }).__xhr = xhr
    const send = XMLHttpRequest.prototype.send
    XMLHttpRequest.prototype.send = function (this: XMLHttpRequest, ...args) {
      xhr.sent += 1
      this.addEventListener('loadend', () => (xhr.done += 1))
      return send.apply(this, args)
    }
  })

  const rows: Row[] = []
  const links: EntityLink[] = []
  const calls: ApiCall[] = []
  const gates: HeldRequests[] = []
  let linkSeq = 0

  const find = (id: string) => rows.find((row) => row.id === id)

  function toEntity(row: Row): DataEntity {
    return {
      id: row.id,
      storage_coordinates: [],
      metadata:
        row.dataset === undefined
          ? []
          : [{ key: 'dataset', data: { name: row.dataset }, artifacts: [] }],
      outgoing_links: links.filter((l) => l.source_id === row.id),
      incoming_links: links.filter((l) => l.target_id === row.id),
    }
  }

  function descendants(anchor: string): Set<string> {
    const found = new Set<string>()
    const queue = [anchor]
    while (queue.length) {
      const current = queue.shift()!
      for (const link of links) {
        if (
          link.source_id === current &&
          link.link_type === 'contains' &&
          !found.has(link.target_id)
        ) {
          found.add(link.target_id)
          queue.push(link.target_id)
        }
      }
    }
    return found
  }

  function matches(node: QueryNode | null | undefined, row: Row): boolean {
    if (!node) return true
    if (node.type === 'group') {
      const results = node.children.map((child) => matches(child, row))
      return node.op === 'or' ? results.some(Boolean) : results.every(Boolean)
    }
    const value = (node.value ?? {}) as { entity_id?: string; link_type?: string }
    if (node.field === 'metadata.dataset' && node.op === 'has_key') return row.dataset !== undefined
    if (node.field === 'links' && node.op === 'has_incoming_link')
      return links.some(
        (l) =>
          l.target_id === row.id &&
          l.source_id === value.entity_id &&
          l.link_type === value.link_type,
      )
    if (node.field === 'links' && node.op === 'no_incoming_link')
      return !links.some((l) => l.target_id === row.id && l.link_type === value.link_type)
    if (node.field === 'links' && node.op === 'descendant_of')
      return descendants(value.entity_id!).has(row.id)
    throw new HttpError(501, `Fake data-api does not evaluate ${JSON.stringify(node)}`)
  }

  // Keyset paging in creation order, like the backend's (created_at, id) cursor.
  function pageOf(
    where: QueryNode | null | undefined,
    cursor: string | null | undefined,
    limit: number,
  ) {
    let after = -1
    if (cursor) {
      after = rows.findIndex((row) => row.id === cursor)
      if (after < 0) throw new HttpError(400, 'Cursor ID not found')
    }
    const all = rows.filter((row) => matches(where, row))
    const rest = rows.filter((row, index) => index > after && matches(where, row))
    const items = rest.slice(0, Math.min(limit, maxPageSize))
    const next = rest.length > items.length ? items[items.length - 1]!.id : null
    return { items, next, total: all.length }
  }

  function answer(call: ApiCall): { status: number; json?: unknown } {
    const { method, path, body } = call
    if (method === 'GET' && path === '/entities/index/full') {
      const json: EntityIndexSnapshot = {
        items: rows.map((r) => r.id),
        next_cursor: null,
        total_count: rows.length,
      }
      return { status: 200, json }
    }
    if (method === 'GET' && path === '/entities/records') {
      const limit = Number(call.params.get('limit') ?? 100)
      const page = pageOf(null, call.params.get('cursor'), limit)
      const json: PaginatedResult<DataEntity> = {
        items: page.items.map(toEntity),
        next_cursor: page.next,
      }
      return { status: 200, json }
    }
    if (method === 'POST' && path === '/entities/query/index') {
      if (!api.indexStreaming) return { status: 404, json: { detail: 'Not Found' } }
      const items = rows.filter((row) => matches(body?.where, row)).map((row) => row.id)
      const json: EntityIndexSnapshot = { items, next_cursor: null, total_count: items.length }
      return { status: 200, json }
    }
    if (method === 'POST' && path === '/entities/query') {
      const page = pageOf(body?.where, body?.cursor, body?.limit ?? 100)
      const json: QueryResponse = {
        results: page.items.map(toEntity),
        next_cursor: page.next,
        total_count: page.total,
      }
      return { status: 200, json }
    }

    const entity = path.match(/^\/entities\/([^/]+)$/)
    if (entity) {
      const row = find(decodeURIComponent(entity[1]!))
      if (!row) throw new HttpError(404, 'Entity not found')
      if (method === 'GET') return { status: 200, json: toEntity(row) }
      if (method === 'DELETE') {
        api.remove(row.id)
        broadcast({ resource: 'data_entity', action: 'deleted', data: { id: row.id } })
        return { status: 204 }
      }
    }

    if (method === 'POST' && path.match(/^\/entities\/[^/]+\/links$/)) {
      const source = decodeURIComponent(path.split('/')[2]!)
      const target = body?.target_id ?? ''
      if (!find(source) || !find(target)) throw new HttpError(404, 'Entity not found')
      if (source === target) throw new HttpError(400, 'Entity cannot link to itself')
      if (descendants(target).has(source)) throw new HttpError(400, 'Link would create a cycle')
      if (links.some((l) => l.source_id === source && l.target_id === target))
        throw new HttpError(409, 'A link with this source, target, and type already exists')
      const created = api.link(source, target)
      broadcast(api.linkEvent('created', created))
      return { status: 200, json: created }
    }
    const link = path.match(/^\/entities\/([^/]+)\/links\/([^/]+)$/)
    if (method === 'DELETE' && link) {
      const index = links.findIndex(
        (l) =>
          l.source_id === decodeURIComponent(link[1]!) && l.id === decodeURIComponent(link[2]!),
      )
      if (index < 0) throw new HttpError(404, 'Link not found')
      broadcast(api.linkEvent('deleted', links.splice(index, 1)[0]!))
      return { status: 204 }
    }
    throw new HttpError(501, `Not mocked: ${method} ${path}`)
  }

  let connect!: (socket: WebSocketRoute) => void
  const socket = new Promise<WebSocketRoute>((resolve) => (connect = resolve))
  await page.routeWebSocket(/\/data-api\/v1\/ws\/events$/, (ws) => connect(ws))
  const broadcast = (event: EventMessage) => {
    if (echo) void api.sendEvent(event)
  }

  await page.route('**/data-api/**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = url.pathname.replace(/^.*\/data-api\/v1/, '')
    if (!path.startsWith('/entities')) return route.fallback()
    const call: ApiCall = {
      method: request.method(),
      path,
      params: url.searchParams,
      body: request.postDataJSON(),
    }
    calls.push(call)

    const gate = gates.find((g) => g.match(call))
    let reply: { status: number; json?: unknown }
    try {
      if (gate?.error) throw new HttpError(gate.error.status, gate.error.detail)
      reply = answer(call)
    } catch (error) {
      if (!(error instanceof HttpError)) throw error
      reply = { status: error.status, json: { detail: error.message } }
    }
    let sent = () => {}
    if (gate) {
      gate.sent.push(new Promise<void>((resolve) => (sent = resolve)))
      gate.count += 1
      await gate.open
    }
    try {
      await route.fulfill(reply.json === undefined ? { status: reply.status } : reply)
    } finally {
      sent()
    }
  })

  const api = {
    /** Every entity request in arrival order. */
    calls,
    /** false answers `POST /entities/query/index` with 404, which switches the view to cursor paging. */
    indexStreaming: true,
    entity(id: string) {
      rows.push({ id })
    },
    dataset(id: string, name: string) {
      rows.push({ id, dataset: name })
    },
    link(source: string, target: string): EntityLink {
      linkSeq += 1
      const created = {
        id: `link-${linkSeq}`,
        source_id: source,
        target_id: target,
        link_type: 'contains',
        properties: {},
      }
      links.push(created)
      return created
    },
    unlink(source: string, target: string): EntityLink {
      const index = links.findIndex((l) => l.source_id === source && l.target_id === target)
      return links.splice(index, 1)[0]!
    },
    /** Deletes an entity and its links, like `DELETE /entities/{id}` (which sends no link events). */
    remove(id: string) {
      rows.splice(
        rows.findIndex((row) => row.id === id),
        1,
      )
      for (let index = links.length - 1; index >= 0; index -= 1) {
        if (links[index]!.source_id === id || links[index]!.target_id === id) links.splice(index, 1)
      }
    },
    /**
     * Holds every matching request until `release()`, so a test chooses the answer order.
     * With `error`, the held requests are answered with it instead.
     */
    hold(match: (call: ApiCall) => boolean, error?: { status: number; detail: string }): Gate {
      let open!: () => void
      const gate: HeldRequests = {
        match,
        open: new Promise<void>((resolve) => (open = resolve)),
        sent: [],
        count: 0,
        error,
      }
      gates.push(gate)
      return {
        held: () => gate.count,
        async release() {
          gates.splice(gates.indexOf(gate), 1)
          open()
          await Promise.all(gate.sent)
        },
      }
    },
    /** Answers every matching request with `error` at once, until `release()`. */
    fail(match: (call: ApiCall) => boolean, error: { status: number; detail: string }): Gate {
      const gate: HeldRequests = { match, open: Promise.resolve(), sent: [], count: 0, error }
      gates.push(gate)
      return {
        held: () => gate.count,
        async release() {
          gates.splice(gates.indexOf(gate), 1)
        },
      }
    },
    /** Pushes an event over the view's WebSocket, as the data-api's event bus does. */
    async sendEvent(event: EventMessage) {
      ;(await socket).send(JSON.stringify(event))
    },
    linkEvent(action: 'created' | 'deleted', link: EntityLink): EventMessage {
      const { id, source_id, target_id, link_type } = link
      return { resource: 'link', action, data: { id, source_id, target_id, link_type } }
    },
    /** Number of the view's requests that have completed. */
    answered: () =>
      page.evaluate(() => (window as unknown as { __xhr: { done: number } }).__xhr.done),
    /** Resolves once no request is in flight and the answers have been applied. */
    async settled() {
      await expect
        .poll(() =>
          page.evaluate(async () => {
            // One macrotask hop: answers are applied in microtasks after `loadend`.
            await new Promise((resolve) => {
              const channel = new MessageChannel()
              channel.port1.onmessage = resolve
              channel.port2.postMessage(null)
            })
            const xhr = (window as unknown as { __xhr: { sent: number; done: number } }).__xhr
            return xhr.sent === xhr.done
          }),
        )
        .toBe(true)
    },
  }
  return api
}

export type FakeDataApi = Awaited<ReturnType<typeof installFakeDataApi>>
