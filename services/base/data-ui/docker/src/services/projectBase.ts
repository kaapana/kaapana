// Same as getProjectBase in @kaapana/base-ui, which this app does not depend on.
// The shell serves the view under /project/<short_id>/ and reloads it on a project switch.
/** '/project/<short_id>' document prefix, or '' when served unscoped. */
export function getProjectBase(): string {
  const slug = window.location.pathname.match(/^\/project\/([^/]+)\//)?.[1]
  return slug ? `/project/${slug}` : ''
}
