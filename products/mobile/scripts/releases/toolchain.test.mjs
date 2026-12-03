import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const read = (name) => readFileSync(new URL(`../../${name}`, import.meta.url), 'utf8')
const { build } = JSON.parse(read('eas.json'))
const resolve = (name) => ({ ...(build[name].extends && resolve(build[name].extends)), ...build[name] })

for (const [tool, installed] of [
    ['node', read('.node-version').trim()],
    ['pnpm', JSON.parse(read('package.json')).packageManager.replace('pnpm@', '')],
]) {
    for (const profile of Object.keys(build)) {
        test(`the ${profile} EAS build profile uses the ${tool} version that the workflows install`, () => {
            assert.equal(resolve(profile)[tool], installed)
        })
    }
}
