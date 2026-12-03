const fs = require('fs')
const path = require('path')

const dist = path.resolve(__dirname, 'dist')
const coreVersionRange = '>=3.14.0-beta.0 <4'

const descriptor = (directory) => {
  const { name } = require(`./${directory}/package.json`)
  const bundle = fs
    .readdirSync(dist)
    .find((file) => file.startsWith(`${directory}.`) && file.endsWith('.js'))
  if (!bundle) {
    throw new Error(`No bundle for ${directory} in ${dist}`)
  }
  return { packageName: name, globalName: name, importPath: bundle, coreVersionRange }
}

const manifest = {
  extensions: [descriptor('extension-nninteractive')],
  modes: [descriptor('mode-nninteractive')],
}

fs.writeFileSync(path.join(dist, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n')
