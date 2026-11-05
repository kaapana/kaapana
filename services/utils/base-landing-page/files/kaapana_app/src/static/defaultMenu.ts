// Built-in fallback for the main menu (left sidebar).
//
// The menu is primarily loaded at runtime from /jsons/defaultMenu.json, which is
// served from the "landing-page-config" ConfigMap and can be overridden via the
// Helm value global.landing_page_menu_b64, which carries the menu JSON base64-encoded
// (see landing-page-kaapana-chart/templates/configmap.yaml for why base64).
// It is only used when that JSON cannot be fetched (e.g. an older ConfigMap without
// the defaultMenu.json key), so the sidebar keeps working during upgrades. It holds
// the plain upstream arrangement on purpose and does NOT mirror the ConfigMap's
// default, which a distribution may have replaced with a layout of its own: this
// file is the last resort when nothing is known, and it keeps every deployment's
// naming out of the image.
//
// Item types:
//   link             internal SPA route; hidden unless the user's roles allow "to"
//                    (OPA policy check), or "alwaysVisible" is true
//   webpage          single iframe page as a top-level entry, referencing an entry of
//                    defaultExternalWebpages.json via {section, subSection}
//   group            collapsible group ("key" identifies the group, "open" expands it
//                    by default); children are internal links ({label, icon, to}) or
//                    iframe pages ({label, icon, section, subSection}) — mixing both
//                    in one group is supported
//   externalSections placeholder: renders all sections from defaultExternalWebpages.json
//                    that are not explicitly pinned via an "externalSection" item
//   externalSection  pins one named section from defaultExternalWebpages.json to this
//                    position ("section" = its key), enabling reordering
//
// Besides "items" (the default layout) the menu object may contain "roleMenus":
//   roleMenus: [{ role: "<keycloak-role>", items: [...] }, ...]
// giving a completely different layout per role. The first entry whose role the
// user has wins; users matching none get "items". Selection happens in the
// "menu" getter (commonData.module.ts); OPA access checks still apply per entry.
export const defaultMenu = {
  items: [
    { type: "link", label: "Home", icon: "mdi-home", to: "/", alwaysVisible: true },
    {
      type: "group",
      key: "workflows",
      label: "Workflows",
      icon: "mdi-gamepad-variant",
      open: true,
      items: [
        { label: "Data Upload", icon: "mdi-cloud-upload", to: "/data-upload" },
        { label: "Datasets", icon: "mdi-view-gallery-outline", to: "/datasets" },
        { label: "Workflow Execution", icon: "mdi-play", to: "/workflow-execution" },
        { label: "Workflow List", icon: "mdi-clipboard-text-outline", to: "/workflows" },
        { label: "Workflow Results", icon: "mdi-chart-bar-stacked", to: "/results-browser" },
        { label: "Instance Overview", icon: "mdi-vector-triangle", to: "/runner-instances" },
        { label: "Active Applications", icon: "mdi-laptop", to: "/active-applications" },
      ],
    },
    { type: "externalSections" },
    { type: "link", label: "Extensions", icon: "mdi-puzzle", to: "/extensions" },
  ],
}

export default defaultMenu
