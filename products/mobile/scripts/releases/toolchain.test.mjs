import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const read = (name) => readFileSync(new URL(`../../${name}`, import.meta.url), 'utf8')
const { node, pnpm } = JSON.parse(read('eas.json')).build.base

test('EAS builds with the Node version that the workflows install', () => {
    assert.equal(node, read('.node-version').trim())
})

test('EAS builds with the pnpm version that the workflows install', () => {
    assert.equal(`pnpm@${pnpm}`, JSON.parse(read('package.json')).packageManager)
})
