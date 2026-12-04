import { resolve } from 'node:path'
import type { Plugin } from 'vite'

const ALIASED_ID = /^(@\/|@shared\/|products\/)/
const ALIAS_IMPORTER = resolve(__dirname, '../src/index.ts')

// vite-tsconfig-paths applies this package's path aliases only to importers inside it, so a product tool
// module in products/*/mcp/tools/ resolves them as if imported from src/. tsc and esbuild read tsconfig.json.
export const productToolsPaths: Plugin = {
    name: 'product-tools-paths',
    resolveId(id, importer) {
        if (!ALIASED_ID.test(id) || !importer?.includes('/products/')) {
            return null
        }
        return this.resolve(id, ALIAS_IMPORTER, { skipSelf: true })
    },
}
