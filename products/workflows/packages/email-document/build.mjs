import { build } from 'esbuild'
import * as path from 'path'
import { fileURLToPath } from 'url'

// One self-contained file, so the Django image needs only node and this bundle to render a document.
await build({
    absWorkingDir: path.dirname(fileURLToPath(import.meta.url)),
    entryPoints: ['src/cli.ts'],
    bundle: true,
    platform: 'node',
    format: 'cjs',
    target: 'node20',
    outfile: 'dist/render-email-document.js',
    legalComments: 'none',
})
