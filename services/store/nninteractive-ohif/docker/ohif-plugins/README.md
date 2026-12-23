# nnInteractive OHIF Plugins

These packages add nnInteractive to OHIF as runtime plugins. They are not part of the OHIF
image. The proxy image builds and serves them. Installing the extension adds them, uninstalling
removes them.

| Package                   | Owns                                                                                                                                                                                                               |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `extension-nninteractive` | A `model/` layer (session/image/object/prompt/coordinate-mapping/segmentation-bridge) under a thin command layer, plus panels, prompt tools, icons, customizations, metadata providers, and runtime subscriptions. |
| `mode-nninteractive`      | Layout, toolbar sections/buttons, hotkeys, and tool-group setup.                                                                                                                                                   |

## How OHIF loads them

1. The proxy Dockerfile runs `pnpm run build`. rspack builds one UMD bundle per package into
   `dist/`, and `write-manifest.js` writes `dist/manifest.json`.
2. The proxy serves `dist/` under `/nninteractive/plugins/`.
3. At startup, OHIF's `kaapana.js` reads that manifest. If it exists, OHIF loads both bundles as
   runtime plugins. If the extension is not installed, the manifest is missing and OHIF loads
   nothing.

## Shared packages

The bundles take React, `@ohif/*`, `@cornerstonejs/core`, `@cornerstonejs/tools`,
`@cornerstonejs/utils`, `@cornerstonejs/metadata`, `dcmjs`, `loglevel` and `gl-matrix` from OHIF (`pluginExternals.js`, copied from OHIF's `.rspack/pluginExternals.js`).
Every other package is bundled, including `@cornerstonejs/adapters` for the SEG export.

Import shared packages only from their main entry. Deep imports such as
`@ohif/extension-default/src/...` are `undefined` in a runtime plugin.

## Upgrading OHIF

When the OHIF version in `services/store/ohif-viewer/docker/Dockerfile` changes:

- copy the new `.rspack/pluginExternals.js` from OHIF,
- align `@cornerstonejs/adapters` in `package.json` with the Cornerstone version OHIF uses, then
  run `pnpm install` to update `pnpm-lock.yaml`,
- set `coreVersionRange` in `write-manifest.js` if the major version changes.

Details: [OHIF runtime plugins](https://docs.ohif.org/deployment/runtime-plugins/).
