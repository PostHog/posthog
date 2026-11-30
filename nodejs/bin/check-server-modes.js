const { PluginServerMode } = require('../dist/common/config')
const { loadServerClass } = require('../dist/servers/load-server')

async function main() {
    const failures = []
    for (const mode of [null, ...Object.values(PluginServerMode)]) {
        try {
            const ServerClass = await loadServerClass(mode)
            if (typeof ServerClass !== 'function') {
                failures.push(`${mode}: got ${typeof ServerClass}, not a class`)
            }
        } catch (error) {
            failures.push(`${mode}: ${error.stack ?? error}`)
        }
    }
    if (failures.length > 0) {
        console.error(failures.join('\n\n'))
        process.exit(1)
    }
    console.log('Every PLUGIN_SERVER_MODE loads a server class')
    process.exit(0)
}

void main()
