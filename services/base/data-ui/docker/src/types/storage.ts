/** A location of an entity's bytes, as storage-api's `GET /entities/{id}/locations` lists it. */
export interface StorageLocation {
  id: string
  store: string
  /** The store's type (`s3`, `pacs`); null with the precedence for a store no longer configured. */
  type: string | null
  download_precedence: number | null
  created_at: string
  locator: Record<string, unknown>
}

/**
 * A file of a location; `size` is null where the store cannot tell it without reading the file,
 * `readable` false for a path storage-api refuses to serve (such as one with `..` segments).
 */
export interface StorageFile {
  path: string
  size: number | null
  readable: boolean
}
