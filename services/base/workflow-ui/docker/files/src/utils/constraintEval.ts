// Best-effort, client-side evaluation of a constraint query against an entity,
// used ONLY to explain WHY a dataset member fails the constraint (the non-match
// reason hint).

import type { FilterNode, QueryNode } from '@/types/dataApi'
import type { DataEntity } from '@/types/dataApi'
import { parseFieldPath } from '@/utils/entityFields'

const isScalar = (v: unknown) => v != null && typeof v !== 'object'
// The server matches strings literally but turns other operands into Python str().
const isText = (t: unknown): t is string => typeof t === 'string'
// Integers beyond 2^53 lost precision in JSON.parse; the server compares them
// exactly. Decimals rounded by JSON.parse cannot be detected and are trusted.
const exact = (v: unknown) => !Number.isInteger(v) || Number.isSafeInteger(v)

// true = passes, false = fails, null = cannot tell client-side. Mirrors data-api
// entity_query.py for metadata fields only; null where it would have to guess.
function evaluateFilter(entity: DataEntity, node: FilterNode): boolean | null {
  const { op, value } = node
  const { root, key, path } = parseFieldPath(node.field)
  if (root !== 'metadata' || !key) return null
  if (op === 'has_key') return path.length ? null : entity.metadata.some((m) => m.key === key)
  let actual: unknown = entity.metadata.find((m) => m.key === key)?.data
  for (const segment of path) {
    // The server's text-key -> yields NULL on a jsonb array; JS would index it.
    if (Array.isArray(actual)) return null
    actual =
      actual !== null && typeof actual === 'object'
        ? (actual as Record<string, unknown>)[segment]
        : undefined
  }
  const items = Array.isArray(value) ? value : value == null ? [] : [value]
  if (!exact(actual) || !items.every(exact)) return null
  switch (op) {
    case 'eq':
      return isScalar(value) ? actual === value : null
    case 'in':
    case 'not_in':
      if (!items.length || !items.every(isScalar)) return null
      return actual !== undefined && items.includes(actual) === (op === 'in')
    case 'contains':
    case 'not_contains': {
      if (!items.length || !items.every(isText)) return null
      if (typeof actual !== 'string' && !Array.isArray(actual)) return false
      const has = (t: string) => actual.includes(t)
      return op === 'contains' ? items.some(has) : !items.some(has)
    }
    case 'starts_with':
    case 'ends_with':
      if (!isText(value)) return null
      if (typeof actual !== 'string') return false
      return op === 'starts_with' ? actual.startsWith(value) : actual.endsWith(value)
    case 'lt':
    case 'lte':
    case 'gt':
    case 'gte': {
      // Strings compare in the database collation.
      if (typeof value !== 'number' && typeof value !== 'boolean') return null
      if (typeof actual !== typeof value) return false
      const [a, b] = [Number(actual), Number(value)]
      return op === 'lt' ? a < b : op === 'lte' ? a <= b : op === 'gt' ? a > b : a >= b
    }
    default:
      return null
  }
}

// data-api drops groups without clauses, so they never settle a parent group.
const isEmptyGroup = (node: QueryNode): boolean =>
  node.type !== 'filter' && (node.children ?? []).every(isEmptyGroup)

function evaluate(entity: DataEntity, node: QueryNode): boolean | null {
  if (node.type === 'filter') return evaluateFilter(entity, node)
  const results = (node.children ?? [])
    .filter((c) => !isEmptyGroup(c))
    .map((c) => evaluate(entity, c))
  // An empty group matches everything; one decisive child settles the group.
  if (!results.length) return true
  const decisive = node.op === 'or'
  if (results.includes(decisive)) return decisive
  return results.includes(null) ? null : !decisive
}

// Leaf filters this entity provably fails; [] when no failure can be proven.
export function failingConstraintClauses(
  entity: DataEntity,
  node: QueryNode | null | undefined,
): FilterNode[] {
  if (!node || evaluate(entity, node) !== false) return []
  if (node.type === 'filter') return [node]
  return node.children.flatMap((c) => failingConstraintClauses(entity, c))
}

export function describeFailure(node: FilterNode): string {
  const field = node.field.replace(/^metadata\./, '')
  if (node.op === 'has_key') return `missing ${field}`
  const val = node.value === undefined ? '' : ` ${JSON.stringify(node.value)}`
  return `${field} ${node.op}${val}`
}
