import { expect, type Page, type WebSocketRoute } from '@playwright/test'
import type {
  DataEntity,
  EntityIndexSnapshot,
  EntityLink,
  EntityLinkCounts,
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
    link_type?: string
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
  notes?: number
  /** Id of a PNG artifact under the key `scan`. */
  image?: string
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
  // Counts the view's requests, so `settled()` knows when all answers have landed, and the
  // events the view has handled (Playwright's socket mock dispatches them as `message` events).
  await page.addInitScript(() => {
    const xhr = { sent: 0, done: 0 }
    const events = { handled: 0 }
    ;(window as unknown as { __xhr: typeof xhr }).__xhr = xhr
    ;(window as unknown as { __events: typeof events }).__events = events
    const send = XMLHttpRequest.prototype.send
    XMLHttpRequest.prototype.send = function (this: XMLHttpRequest, ...args) {
      xhr.sent += 1
      this.addEventListener('loadend', () => (xhr.done += 1))
      return send.apply(this, args)
    }
    const dispatch = EventTarget.prototype.dispatchEvent
    EventTarget.prototype.dispatchEvent = function (this: EventTarget, event: Event) {
      const result = dispatch.call(this, event)
      if (event.type === 'message' && 'binaryType' in this) events.handled += 1
      return result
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
      metadata: [
        ...(row.dataset === undefined
          ? []
          : [{ key: 'dataset', data: { name: row.dataset }, artifacts: [] }]),
        ...(row.notes ? [{ key: 'note', data: { n: row.notes }, artifacts: [] }] : []),
        ...(row.image
          ? [
              {
                key: 'scan',
                data: {},
                artifacts: [{ id: row.image, filename: 'scan.png', content_type: 'image/png' }],
              },
            ]
          : []),
      ],
    }
  }

  // Positions in (link_type, other end) order, opaque to the view like the backend's cursor.
  type Position = [string, string]
  const before = (a: Position, b: Position) => a[0] < b[0] || (a[0] === b[0] && a[1] < b[1])
  const encodeCursor = (position: Position) =>
    Buffer.from(JSON.stringify(position)).toString('base64url')
  function decodeCursor(cursor: string): Position {
    try {
      const position: unknown = JSON.parse(Buffer.from(cursor, 'base64url').toString())
      if (
        Array.isArray(position) &&
        position.length === 2 &&
        position.every((part) => typeof part === 'string')
      )
        return position as Position
    } catch {
      // answered below
    }
    throw new HttpError(400, 'Invalid cursor; pass the next_cursor of a previous page unchanged')
  }

  // GET /entities/{id}/links: one direction, ordered by (link_type, other end); a cursor is a
  // position, so links deleted meanwhile never break the walk.
  function linkPage(id: string, params: URLSearchParams): PaginatedResult<EntityLink> {
    const direction = params.get('direction')
    const limit = Number(params.get('limit') ?? 100)
    if (direction !== 'outgoing' && direction !== 'incoming')
      throw new HttpError(422, 'direction must be outgoing or incoming')
    if (!Number.isInteger(limit) || limit < 1 || limit > 1000)
      throw new HttpError(422, 'limit must be 1 to 1000')
    const cursor = params.get('cursor')
    const after = cursor === null ? null : decodeCursor(cursor)
    if (!find(id)) throw new HttpError(404, 'Entity not found')
    const [own, peer] =
      direction === 'outgoing'
        ? (['source_id', 'target_id'] as const)
        : (['target_id', 'source_id'] as const)
    const typeParam = params.get('link_type')
    const type = typeParam === null ? undefined : linkType(typeParam)
    const peerId = params.get('peer_id')
    const position = (link: EntityLink): Position => [link.link_type, link[peer]]
    const rest = links
      .filter(
        (link) =>
          link[own] === id &&
          (type === undefined || link.link_type === type) &&
          (peerId === null || link[peer] === peerId) &&
          (after === null || before(after, position(link))),
      )
      .sort((a, b) => (before(position(a), position(b)) ? -1 : 1))
    const items = rest.slice(0, Math.min(limit, maxPageSize))
    const last = items[items.length - 1]
    return {
      items,
      next_cursor: rest.length > items.length && last ? encodeCursor(position(last)) : null,
    }
  }

  function linkCounts(id: string): EntityLinkCounts {
    if (!find(id)) throw new HttpError(404, 'Entity not found')
    const counts: EntityLinkCounts = { outgoing: {}, incoming: {} }
    for (const link of links) {
      if (link.source_id === id)
        counts.outgoing[link.link_type] = (counts.outgoing[link.link_type] ?? 0) + 1
      if (link.target_id === id)
        counts.incoming[link.link_type] = (counts.incoming[link.link_type] ?? 0) + 1
    }
    return counts
  }

  // Like the backend: trimmed and lower-cased, never empty.
  function linkType(value: string): string {
    const type = value.trim().toLowerCase()
    if (!type) throw new HttpError(400, 'link_type must not be empty')
    return type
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

    const linkList = path.match(/^\/entities\/([^/]+)\/links(\/counts)?$/)
    if (method === 'GET' && linkList) {
      const id = decodeURIComponent(linkList[1]!)
      const json = linkList[2] ? linkCounts(id) : linkPage(id, call.params)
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
      const type = linkType(body?.link_type ?? '')
      if (source === target) throw new HttpError(400, 'Entity cannot link to itself')
      // Only `contains` is cycle-checked; duplicates are per (source, target, type).
      if (type === 'contains' && descendants(target).has(source))
        throw new HttpError(400, 'Link would create a cycle')
      if (!find(source) || !find(target)) throw new HttpError(404, 'Entity not found')
      if (
        links.some((l) => l.source_id === source && l.target_id === target && l.link_type === type)
      )
        throw new HttpError(409, 'A link with this source, target, and type already exists')
      const created = api.link(source, target, type)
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
  let socket = new Promise<WebSocketRoute>((resolve) => (connect = resolve))
  let connections = 0
  let socketUrl = ''
  await page.routeWebSocket(/\/data-api\/v1\/ws\/events$/, (ws) => {
    connections += 1
    socketUrl = ws.url()
    connect(ws)
    socket = Promise.resolve(ws)
  })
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
    entity(id: string, image?: string) {
      rows.push({ id, image })
    },
    dataset(id: string, name: string) {
      rows.push({ id, dataset: name })
    },
    link(source: string, target: string, linkType = 'contains'): EntityLink {
      linkSeq += 1
      const created = {
        id: `link-${linkSeq}`,
        source_id: source,
        target_id: target,
        link_type: linkType,
        properties: {},
      }
      links.push(created)
      return created
    },
    unlink(source: string, target: string): EntityLink {
      const index = links.findIndex((l) => l.source_id === source && l.target_id === target)
      return links.splice(index, 1)[0]!
    },
    /** Changes an entity's metadata, without an event. */
    touch(id: string) {
      const row = find(id)!
      row.notes = (row.notes ?? 0) + 1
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
    /**
     * Pushes an event over the view's WebSocket, as the data-api's event bus does; the bus
     * also sends several in one `{ batch }` frame.
     */
    async sendEvent(event: EventMessage | { batch: EventMessage[] }) {
      ;(await socket).send(JSON.stringify(event))
    },
    /** Closes the view's event socket, as the data-api does when it may have missed events. */
    async closeSocket() {
      await (await socket).close()
    },
    /** Number of times the view has opened its event socket. */
    connections: () => connections,
    /** URL of the event socket the view opened last. */
    socketUrl: () => socketUrl,
    linkEvent(action: 'created' | 'deleted', link: EntityLink): EventMessage {
      const { id, source_id, target_id, link_type } = link
      return { resource: 'link', action, data: { id, source_id, target_id, link_type } }
    },
    /** Number of events the view has handled. */
    handled: () =>
      page.evaluate(
        () => (window as unknown as { __events: { handled: number } }).__events.handled,
      ),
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
