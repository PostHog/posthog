const { getDefaultConfig } = require('expo/metro-config')

module.exports = (async () => {
    await import('./scripts/generate-brand-fonts.mjs')

    const config = getDefaultConfig(__dirname)
    config.resolver.sourceExts.push('replay')
    config.transformer.babelTransformerPath = require.resolve('./metro.transformer.js')
    return config
})()
