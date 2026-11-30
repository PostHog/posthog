import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const read = (name) => readFileSync(new URL(`../../${name}`, import.meta.url), 'utf8')
const profiles = Object.values(JSON.parse(read('eas.json')).build)

for (const [tool, installed] of [
    ['node', read('.node-version').trim()],
    ['pnpm', JSON.parse(read('package.json')).packageManager.replace('pnpm@', '')],
]) {
    test(`every EAS build profile uses the ${tool} version that the workflows install`, () => {
        assert.deepEqual(profiles.map((profile) => profile[tool]).filter(Boolean), [installed])
    })
}
