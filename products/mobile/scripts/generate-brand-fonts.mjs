import { mkdir, readFile, rename, writeFile } from 'node:fs/promises'
import { basename } from 'node:path'

import { roundHog } from '@posthog/brand/fonts'
import { decompress } from 'wawoff2'

const output = new URL('../node_modules/.cache/posthog/roundhog/', import.meta.url)

await mkdir(output, { recursive: true })
for (const face of roundHog.faces) {
    const source = new URL(face.url)
    const name = basename(source.pathname, '.woff2')
    const pending = new URL(`${name}.${process.pid}.tmp`, output)
    await writeFile(pending, await decompress(await readFile(source)))
    await rename(pending, new URL(`${name}.ttf`, output))
}
