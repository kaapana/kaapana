const path = require('path')
const rspack = require('@rspack/core')
const pluginExternals = require('./pluginExternals.js')

const sharedCornerstonePackages = pluginExternals.hostSharedPackages.filter((name) =>
  name.startsWith('@cornerstonejs/'),
)

const externals = pluginExternals.flatMap((entry) =>
  entry instanceof RegExp && entry.source === '^@cornerstonejs'
    ? sharedCornerstonePackages
    : [entry],
)

const plugin = (directory) => {
  const pkg = require(`./${directory}/package.json`)
  return {
    name: directory,
    mode: 'production',
    devtool: 'source-map',
    entry: { [directory]: path.resolve(__dirname, directory, 'src/index.ts') },
    output: {
      path: path.resolve(__dirname, 'dist'),
      filename: '[name].[contenthash].js',
      library: { name: pkg.name, type: 'umd' },
      globalObject: "typeof self !== 'undefined' ? self : this",
    },
    externals,
    resolve: { extensions: ['.ts', '.tsx', '.js', '.jsx', '.json'] },
    module: {
      rules: [
        {
          test: /\.[jt]sx?$/,
          exclude: /node_modules/,
          loader: 'builtin:swc-loader',
          options: {
            jsc: {
              parser: { syntax: 'typescript', tsx: true },
              transform: { react: { runtime: 'automatic' } },
            },
          },
        },
      ],
    },
    plugins: [new rspack.optimize.LimitChunkCountPlugin({ maxChunks: 1 })],
  }
}

module.exports = [plugin('extension-nninteractive'), plugin('mode-nninteractive')]
