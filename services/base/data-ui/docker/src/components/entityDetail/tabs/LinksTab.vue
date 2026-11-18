<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { DataEntity, EntityLink, EntityLinkCounts } from '@/types/domain'
import { fetchEntityLinks, LINK_PAGE_LIMIT } from '@/services/api'
import { useEntityStore } from '@/stores/entityStore'
import LinkRow from '@/components/entityDetail/links/LinkRow.vue'

type Direction = 'outgoing' | 'incoming'

interface LinkList {
  links: EntityLink[]
  cursor: string | null
  // Per list, not per tab: a list a reload or another entity replaced may still be loading.
  loadingMore: boolean
}

const props = defineProps<{
  entity: DataEntity
  /** The dialog's tab badge counts; null while they load or when they failed. */
  counts: EntityLinkCounts | null
  countsError: string | null
  navigateToEntity: (id: string | null | undefined) => void
}>()

const store = useEntityStore()

const CONTAINS = 'contains'
const PAGE_SIZE = 200

// Null until the first pages of the shown entity are in.
const pages = ref<Record<Direction, LinkList> | null>(null)
const loadError = ref<string | null>(null)
// Bumped by every reload; an older reload's answer is dropped.
let loadSeq = 0

const outgoingByType = computed(() => groupByType('outgoing'))
const incomingByType = computed(() => groupByType('incoming'))

// The first `want` links of a direction (or all it has), a page of up to the limit at a time.
async function fetchList(entityId: string, direction: Direction, want: number): Promise<LinkList> {
  const list: LinkList = { links: [], cursor: null, loadingMore: false }
  do {
    const page = await fetchEntityLinks(entityId, {
      direction,
      cursor: list.cursor,
      limit: Math.min(LINK_PAGE_LIMIT, want - list.links.length),
    })
    list.links.push(...page.items)
    list.cursor = page.next_cursor
  } while (list.cursor && list.links.length < want)
  return list
}

async function loadLinks() {
  const seq = ++loadSeq
  const entityId = props.entity.id
  try {
    const [outgoing, incoming] = await Promise.all(
      (['outgoing', 'incoming'] as const).map((direction) => {
        // A reload keeps the rows "Load more" added.
        const shown = pages.value?.[direction].links.length ?? 0
        return fetchList(entityId, direction, Math.max(PAGE_SIZE, shown))
      }),
    )
    if (seq !== loadSeq) {
      return
    }
    // A row renders only when its link object changes. A link never changes, so a known id
    // keeps its object and a reload renders only the rows that are new.
    const known = new Map(
      [...(pages.value?.outgoing.links ?? []), ...(pages.value?.incoming.links ?? [])].map(
        (link) => [link.id, link],
      ),
    )
    for (const list of [outgoing!, incoming!]) {
      list.links = list.links.map((link) => known.get(link.id) ?? link)
    }
    pages.value = { outgoing: outgoing!, incoming: incoming! }
    loadError.value = null
  } catch (error) {
    if (seq === loadSeq) {
      loadError.value = error instanceof Error ? error.message : 'Failed to load links'
    }
  }
}

async function loadMore(direction: Direction) {
  // The page goes into the list it continues: a reload meanwhile replaces that list, and
  // the page, whose cursor points into the old one, is dropped with it.
  const shown = pages.value?.[direction]
  // One page at a time: a second request from the same cursor would add its rows twice.
  if (!shown?.cursor || shown.loadingMore) {
    return
  }
  shown.loadingMore = true
  try {
    const page = await fetchEntityLinks(props.entity.id, {
      direction,
      cursor: shown.cursor,
      limit: PAGE_SIZE,
    })
    shown.links.push(...page.items)
    shown.cursor = page.next_cursor
  } catch (error) {
    // Like its page, the error of a replaced list is dropped.
    if (shown === pages.value?.[direction]) {
      loadError.value = error instanceof Error ? error.message : 'Failed to load links'
    }
  } finally {
    shown.loadingMore = false
  }
}

watch(
  [() => props.entity.id, () => store.linkRevisions[props.entity.id], () => store.linkEpoch],
  ([id], previous) => {
    if (id !== previous?.[0]) {
      pages.value = null
    }
    void loadLinks()
  },
  { immediate: true },
)

function groupByType(
  direction: Direction,
): Array<{ type: string; links: EntityLink[]; label: string }> {
  const list = pages.value?.[direction]
  const buckets = new Map<string, EntityLink[]>()
  for (const link of list?.links ?? []) {
    const bucket = buckets.get(link.link_type) ?? []
    bucket.push(link)
    buckets.set(link.link_type, bucket)
  }
  // Without counts (loading or failed) the loaded rows stand in for them, as a lower bound
  // for the type the list stops in while it has more pages.
  const cutOff = list?.cursor ? list.links[list.links.length - 1]?.link_type : undefined
  return Array.from(buckets.entries())
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([type, items]) => {
      const count = props.counts?.[direction][type]
      const label = String(count ?? `${items.length}${type === cutOff ? '+' : ''}`)
      return { type, links: items, label: `${label} link${label === '1' ? '' : 's'}` }
    })
}

const addingChild = ref(false)
const addChildTargetId = ref('')
const addBusy = ref(false)
const localError = ref<string | null>(null)
const removingLinkId = ref<string | null>(null)
const removeError = ref<string | null>(null)

// The dialog reuses this tab when navigating to a linked entity.
watch(
  () => props.entity.id,
  () => (removeError.value = null),
)

function openAddChild() {
  addingChild.value = true
  addChildTargetId.value = ''
  localError.value = null
}

function closeAddChild() {
  addingChild.value = false
  addChildTargetId.value = ''
  localError.value = null
}

async function submitAddChild() {
  const target = addChildTargetId.value.trim()
  if (!target) {
    localError.value = 'Enter a target entity UUID'
    return
  }
  if (target === props.entity.id) {
    localError.value = 'An entity cannot contain itself'
    return
  }
  addBusy.value = true
  localError.value = null
  try {
    await store.createLinkAction(props.entity.id, {
      target_id: target,
      link_type: CONTAINS,
    })
    closeAddChild()
  } catch (error) {
    localError.value = error instanceof Error ? error.message : 'Failed to create link'
  } finally {
    addBusy.value = false
  }
}

async function removeLink(link: EntityLink) {
  removingLinkId.value = link.id
  removeError.value = null
  try {
    await store.deleteLinkAction(link.source_id, link)
    // The reload waits for the coalescing delay; the row goes now.
    for (const shown of Object.values(pages.value ?? {})) {
      shown.links = shown.links.filter((other) => other.id !== link.id)
    }
  } catch (error) {
    removeError.value = error instanceof Error ? error.message : 'Failed to delete link'
  } finally {
    removingLinkId.value = null
  }
}
</script>

<template>
  <div class="links-tab">
    <v-alert v-if="removeError" type="error" variant="tonal" density="compact" class="mb-3">
      {{ removeError }}
    </v-alert>
    <v-alert v-if="countsError" type="error" variant="tonal" density="compact" class="mb-3">
      Could not count the links: {{ countsError }}
    </v-alert>
    <v-alert v-if="loadError" type="error" variant="tonal" density="compact" class="mb-3">
      {{ loadError }}
    </v-alert>
    <section class="link-section">
      <header class="link-section__header">
        <div>
          <div class="text-subtitle-1">Outgoing</div>
          <div class="text-caption text-medium-emphasis">
            Edges originating from this entity
          </div>
        </div>
        <v-btn
          size="small"
          color="primary"
          variant="tonal"
          prepend-icon="mdi-plus"
          @click="openAddChild"
        >
          Add child (contains)
        </v-btn>
      </header>

      <v-expand-transition>
        <v-card v-if="addingChild" class="add-card" variant="outlined">
          <v-card-text>
            <v-text-field
              v-model="addChildTargetId"
              label="Target entity UUID"
              variant="outlined"
              density="compact"
              :error-messages="localError ? [localError] : []"
              :disabled="addBusy"
              autofocus
              @keyup.enter="submitAddChild"
            />
            <div class="d-flex gap-2 justify-end">
              <v-btn variant="text" :disabled="addBusy" @click="closeAddChild">Cancel</v-btn>
              <v-btn color="primary" :loading="addBusy" @click="submitAddChild">Add link</v-btn>
            </div>
          </v-card-text>
        </v-card>
      </v-expand-transition>

      <v-alert
        v-if="pages && !outgoingByType.length"
        type="info"
        variant="tonal"
        density="comfortable"
      >
        No outgoing links yet.
      </v-alert>

      <div
        v-for="group in outgoingByType"
        :key="`out-${group.type}`"
        class="link-group"
      >
        <div class="link-group__header">
          <v-chip size="small" variant="tonal" color="primary">{{ group.type }}</v-chip>
          <span class="text-caption text-medium-emphasis">
            {{ group.label }}
          </span>
        </div>
        <v-list density="compact" class="link-list">
          <LinkRow
            v-for="link in group.links"
            :key="link.id"
            :link="link"
            outgoing
            :removable="group.type === CONTAINS"
            :removing="removingLinkId === link.id"
            @navigate="navigateToEntity"
            @remove="removeLink"
          />
        </v-list>
      </div>
      <v-btn
        v-if="pages?.outgoing.cursor"
        variant="text"
        size="small"
        :loading="pages.outgoing.loadingMore"
        @click="loadMore('outgoing')"
      >
        Load more
      </v-btn>
    </section>

    <v-divider class="my-4"></v-divider>

    <section class="link-section">
      <header class="link-section__header">
        <div>
          <div class="text-subtitle-1">Incoming</div>
          <div class="text-caption text-medium-emphasis">
            Edges pointing at this entity
          </div>
        </div>
      </header>

      <v-alert
        v-if="pages && !incomingByType.length"
        type="info"
        variant="tonal"
        density="comfortable"
      >
        No incoming links yet.
      </v-alert>

      <div
        v-for="group in incomingByType"
        :key="`in-${group.type}`"
        class="link-group"
      >
        <div class="link-group__header">
          <v-chip size="small" variant="tonal" color="primary">{{ group.type }}</v-chip>
          <span class="text-caption text-medium-emphasis">
            {{ group.label }}
          </span>
        </div>
        <v-list density="compact" class="link-list">
          <LinkRow
            v-for="link in group.links"
            :key="link.id"
            :link="link"
            :outgoing="false"
            :removable="false"
            :removing="false"
            @navigate="navigateToEntity"
          />
        </v-list>
      </div>
      <v-btn
        v-if="pages?.incoming.cursor"
        variant="text"
        size="small"
        :loading="pages.incoming.loadingMore"
        @click="loadMore('incoming')"
      >
        Load more
      </v-btn>
    </section>
  </div>
</template>

<style scoped>
.links-tab {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.link-section__header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  margin-bottom: 12px;
}

.link-group {
  margin-top: 12px;
}

.link-group__header {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}

.link-list {
  padding: 0;
  background: transparent;
}

.add-card {
  margin-bottom: 12px;
}

.gap-2 {
  gap: 8px;
}
</style>
