import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const read = (name) => readFileSync(new URL(`../../${name}`, import.meta.url), 'utf8')
const profiles = Object.values(JSON.parse(read('eas.json')).build)
const versions = (tool) => profiles.map((profile) => profile[tool]).filter(Boolean)

test('every EAS build profile uses the Node version that the workflows install', () => {
    assert.deepEqual(versions('node'), [read('.node-version').trim()])
})

test('every EAS build profile uses the pnpm version that the workflows install', () => {
    assert.deepEqual(
        versions('pnpm').map((version) => `pnpm@${version}`),
        [JSON.parse(read('package.json')).packageManager]
    )
})
