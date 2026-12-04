jest.mock('../src/shared-image-command')

import * as core from '@actions/core'
import * as path from 'path'
import {mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'fs'
import {tmpdir} from 'os'
import * as yaml from 'js-yaml'
import {command} from '../src/shared-image-command'
import {run} from '../src/inspect'
import {POLICY_PATH} from '../src/shared-image-releases'
import * as publisher from '../src/shared-image-publisher'

jest.mock('@actions/core', () => ({getInput: jest.fn(), setOutput: jest.fn(), setFailed: jest.fn()}))

const destination = {repository: 'posthog-temporal-workers/data-warehouse-metadata'}
const inputs: Record<string, string> = {
  'working-directory': path.join(__dirname, '../../paths-filter'),
  'shared-image-policy': '__tests__/fixtures/shared-image-policy.yaml',
  'shared-image-repository': 'posthog-cloud'
}

describe('inspect action inputs and outputs', () => {
  test('requires the source repository through the Actions runtime input contract', async () => {
    const actual = jest.requireActual<typeof core>('@actions/core')
    const environment = {...process.env}
    try {
      for (const [name, value] of Object.entries(inputs)) process.env[`INPUT_${name.toUpperCase()}`] = value
      delete process.env['INPUT_SHARED-IMAGE-REPOSITORY']
      jest.mocked(core.getInput).mockImplementation(actual.getInput)
      await run()
      expect(core.setOutput).not.toHaveBeenCalled()
      expect(core.setFailed).toHaveBeenCalledWith('Input required and not supplied: shared-image-repository')
    } finally {
      process.env = environment
    }
  })

  test.each(['inspect', ''])('resolves offline bindings with operation %s', async operation => {
    jest.mocked(core.getInput).mockImplementation(name => name === 'shared-image-operation' ? operation : inputs[name] || '')
    await run()
    expect(core.setFailed).not.toHaveBeenCalled()
    expect(core.setOutput).toHaveBeenCalledWith('channels', 'true')
    expect(core.setOutput).toHaveBeenCalledWith('bindings', JSON.stringify({'posthog-cloud': {'dw-metadata': destination}}))
  })

  test('an empty configured channel set emits false and the resolved empty map', async () => {
    const scratch = mkdtempSync(path.join(tmpdir(), 'shared-image-empty-'))
    try {
      const policyFile = path.join(scratch, POLICY_PATH)
      mkdirSync(path.dirname(policyFile), {recursive: true})
      writeFileSync(policyFile, JSON.stringify({
        version: 1, filters: {}, images: {'posthog-cloud': {channels: {}}}
      }))
      jest.mocked(core.getInput).mockImplementation(name => {
        if (name === 'working-directory') return scratch
        if (name === 'shared-image-policy') return ''
        return inputs[name] || ''
      })
      await run()
      expect(core.setFailed).not.toHaveBeenCalled()
      expect(core.setOutput).toHaveBeenCalledWith('channels', 'false')
      expect(core.setOutput).toHaveBeenCalledWith('bindings', '{"posthog-cloud":{}}')
    } finally {
      rmSync(scratch, {recursive: true, force: true})
    }
  })

  const runWithModifiedPolicy = async (
    mutate: (document: {version: number; filters: Record<string, unknown>; images: Record<string, {channels: Record<string, unknown>}>}) => void,
    repository = inputs['shared-image-repository']
  ): Promise<void> => {
    const scratch = mkdtempSync(path.join(tmpdir(), 'shared-image-multi-'))
    try {
      const fixturePath = path.join(inputs['working-directory'], inputs['shared-image-policy'])
      const document = yaml.load(readFileSync(fixturePath, 'utf8')) as {
        version: number
        filters: Record<string, unknown>
        images: Record<string, {channels: Record<string, unknown>}>
      }
      mutate(document)
      const policyFile = path.join(scratch, POLICY_PATH)
      mkdirSync(path.dirname(policyFile), {recursive: true})
      writeFileSync(policyFile, yaml.dump(document))
      jest.mocked(core.getInput).mockImplementation(name => {
        if (name === 'working-directory') return scratch
        if (name === 'shared-image-policy') return ''
        if (name === 'shared-image-repository') return repository
        return inputs[name] || ''
      })
      await run()
    } finally {
      rmSync(scratch, {recursive: true, force: true})
    }
  }

  test('rejects an image not named by the policy without emitting bindings', async () => {
    jest.mocked(core.getInput).mockImplementation(key => key === 'shared-image-repository' ? 'unknown-image' : inputs[key] || '')
    await run()
    expect(core.setOutput).not.toHaveBeenCalled()
    expect(core.setFailed).toHaveBeenCalledWith('Unknown source build repository: unknown-image')

    jest.mocked(core.setOutput).mockClear()
    jest.mocked(core.setFailed).mockClear()
    await runWithModifiedPolicy(document => {
      document.filters.nodeWorker = ['nodejs/**']
      document.images['posthog-node'] = {channels: {consumer: {repository: 'posthog-node-workers/consumer', filter: 'nodeWorker'}}}
    }, 'unlisted-image')
    expect(core.setOutput).not.toHaveBeenCalled()
    expect(core.setFailed).toHaveBeenCalledWith('Unknown source build repository: unlisted-image')
  })

  test.each([
    ['posthog-cloud', false, 'true', {'posthog-cloud': {'dw-metadata': destination}}],
    ['posthog-node', false, 'true', {'posthog-node': {consumer: {repository: 'posthog-node-workers/consumer'}}}],
    ['posthog-cloud', true, 'false', {'posthog-cloud': {}}]
  ])('inspects a two-image policy for %s (emptyOwn=%s, channels=%s)', async (repository, emptyOwn, expectedChannels, expectedBindings) => {
    await runWithModifiedPolicy(document => {
      document.filters.nodeWorker = ['nodejs/**']
      document.images['posthog-node'] = {channels: {consumer: {repository: 'posthog-node-workers/consumer', filter: 'nodeWorker'}}}
      if (emptyOwn) document.images['posthog-cloud'].channels = {}
    }, repository)
    expect(core.setFailed).not.toHaveBeenCalled()
    expect(core.setOutput).toHaveBeenCalledWith('channels', expectedChannels)
    expect(core.setOutput).toHaveBeenCalledWith('bindings', JSON.stringify(expectedBindings))
  })

  test.each([
    ['shared-image-operation', 'unknown', 'Unknown shared-image operation: unknown'],
    ['shared-image-repository', 'UPPER/image', 'Invalid source build repository: UPPER/image'],
    ['shared-image-repository', '__proto__', 'Invalid source build repository: __proto__'],
    ['shared-image-repository', '123456789012.dkr.ecr.us-east-1.amazonaws.com/posthog-cloud:latest', 'Invalid source build repository']
  ])('rejects invalid %s=%s by name without emitting bindings', async (name, value, error) => {
    jest.mocked(core.getInput).mockImplementation(key => key === name ? value : inputs[key] || '')
    await run()
    expect(core.setOutput).not.toHaveBeenCalled()
    expect(core.setFailed).toHaveBeenCalledWith(expect.stringContaining(error))
  })

  test('rejects cross-image destination conflicts during inspect without emitting bindings', async () => {
    await runWithModifiedPolicy(document => {
      document.filters.nodeWorker = ['nodejs/**']
      document.images['posthog-node'] = {channels: {consumer: {repository: destination.repository, filter: 'nodeWorker'}}}
    })
    expect(core.setOutput).not.toHaveBeenCalled()
    expect(core.setFailed).toHaveBeenCalledWith(expect.stringContaining('conflicting destination'))
  })
})

describe('publisher input gates', () => {
  test.each([true, false])('publication step reports blocked=%s', async blocked => {
    const environment = {...process.env}
    const scratch = mkdtempSync(path.join(tmpdir(), 'shared-image-results-'))
    const publish = jest.spyOn(publisher, 'publishChannels').mockResolvedValue([
      {channel: 'posthog-cloud/worker', decision: blocked ? 'blocked' : 'published'},
      {channel: 'posthog-cloud/other', decision: 'published'}
    ])
    try {
      const event = path.join(scratch, 'event.json')
      writeFileSync(event, JSON.stringify({repository: {default_branch: 'main'}}))
      process.env.GITHUB_EVENT_PATH = event
      process.env.GITHUB_REF = 'refs/heads/main'
      process.env.GITHUB_EVENT_NAME = 'push'
      const publishInputs: Record<string, string> = {
        ...inputs, 'shared-image-operation': 'publish',
        'shared-image-registry': '123456789012.dkr.ecr.us-east-1.amazonaws.com',
        'shared-image-budgets': '{}'
      }
      jest.mocked(core.getInput).mockImplementation(name => publishInputs[name] || '')
      await run()
      expect(publish).toHaveBeenCalledTimes(1)
      if (blocked) expect(core.setFailed).toHaveBeenCalledWith('Shared-image channels blocked (inspect publication evidence): posthog-cloud/worker')
      else expect(core.setFailed).not.toHaveBeenCalled()
    } finally {
      publish.mockRestore()
      process.env = environment
      rmSync(scratch, {recursive: true, force: true})
    }
  })

  test('lists multiple blocked channels in result order in one annotation and omits non-blocked channels', async () => {
    const environment = {...process.env}
    const scratch = mkdtempSync(path.join(tmpdir(), 'shared-image-multi-blocked-'))
    const publish = jest.spyOn(publisher, 'publishChannels').mockResolvedValue([
      {channel: 'posthog-cloud/second', decision: 'blocked', reason: 'timeout'},
      {channel: 'posthog-cloud/unchanged', decision: 'unchanged'},
      {channel: 'posthog-cloud/present', decision: 'present'},
      {channel: 'posthog-cloud/first', decision: 'blocked', reason: 'denied'},
      {channel: 'posthog-cloud/older', decision: 'older-revision'}
    ])
    try {
      const event = path.join(scratch, 'event.json')
      writeFileSync(event, JSON.stringify({repository: {default_branch: 'main'}}))
      process.env.GITHUB_EVENT_PATH = event
      process.env.GITHUB_REF = 'refs/heads/main'
      process.env.GITHUB_EVENT_NAME = 'push'
      const publishInputs: Record<string, string> = {
        ...inputs, 'shared-image-operation': 'publish',
        'shared-image-registry': '123456789012.dkr.ecr.us-east-1.amazonaws.com',
        'shared-image-budgets': '{}'
      }
      jest.mocked(core.getInput).mockImplementation(name => publishInputs[name] || '')
      await run()
      expect(core.setFailed).toHaveBeenCalledTimes(1)
      expect(core.setFailed).toHaveBeenCalledWith(
        'Shared-image channels blocked (inspect publication evidence): posthog-cloud/second, posthog-cloud/first'
      )
    } finally {
      publish.mockRestore()
      process.env = environment
      rmSync(scratch, {recursive: true, force: true})
    }
  })

  test('shortens the blocked-channel annotation with a remainder count when the full list exceeds 4096 characters', async () => {
    const environment = {...process.env}
    const scratch = mkdtempSync(path.join(tmpdir(), 'shared-image-long-blocked-'))
    const longImage = 'a'.repeat(256)
    const longChannels = Array.from({length: 100}, (_, index) => `${longImage}/${String(index).padStart(3, '0')}-${'b'.repeat(59)}`)
    const publish = jest.spyOn(publisher, 'publishChannels').mockResolvedValue(
      longChannels.map(channel => ({channel, decision: 'blocked' as const}))
    )
    try {
      const event = path.join(scratch, 'event.json')
      writeFileSync(event, JSON.stringify({repository: {default_branch: 'main'}}))
      process.env.GITHUB_EVENT_PATH = event
      process.env.GITHUB_REF = 'refs/heads/main'
      process.env.GITHUB_EVENT_NAME = 'push'
      const publishInputs: Record<string, string> = {
        ...inputs, 'shared-image-operation': 'publish',
        'shared-image-registry': '123456789012.dkr.ecr.us-east-1.amazonaws.com',
        'shared-image-budgets': '{}'
      }
      jest.mocked(core.getInput).mockImplementation(name => publishInputs[name] || '')
      await run()
      expect(core.setFailed).toHaveBeenCalledTimes(1)
      const message = jest.mocked(core.setFailed).mock.calls[0][0] as string
      expect(message.length).toBeLessThanOrEqual(4096)
      expect(message).toBe(
        `Shared-image channels blocked (inspect publication evidence): ${longChannels.slice(0, 12).join(', ')} (+88 more)`
      )
    } finally {
      publish.mockRestore()
      process.env = environment
      rmSync(scratch, {recursive: true, force: true})
    }
  })

  test.each([['publish', 'shared-image-registry']])('requires %s input %s through the Actions runtime input contract', async (operation, missing) => {
    const actual = jest.requireActual<typeof core>('@actions/core')
    const environment = {...process.env}
    const scratch = mkdtempSync(path.join(tmpdir(), 'shared-image-input-'))
    try {
      const event = path.join(scratch, 'event.json')
      writeFileSync(event, JSON.stringify({repository: {default_branch: 'main'}}))
      process.env.GITHUB_EVENT_PATH = event
      process.env.GITHUB_REF = 'refs/heads/main'
      process.env['INPUT_SHARED-IMAGE-OPERATION'] = operation
      process.env['INPUT_SHARED-IMAGE-FORCE'] = '[]'
      process.env['INPUT_SHARED-IMAGE-BOOTSTRAP'] = ''
      for (const [name, value] of Object.entries(inputs)) process.env[`INPUT_${name.toUpperCase()}`] = value
      delete process.env[`INPUT_${missing.toUpperCase()}`]
      jest.mocked(core.getInput).mockImplementation(actual.getInput)
      await run()
      expect(core.setOutput).not.toHaveBeenCalled()
      expect(core.setFailed).toHaveBeenCalledWith(`Input required and not supplied: ${missing}`)
    } finally {
      process.env = environment
      rmSync(scratch, {recursive: true, force: true})
    }
  })

  test('inspection does not parse publication requests', async () => {
    jest.mocked(core.getInput).mockImplementation(name => {
      if (name === 'shared-image-force' || name === 'shared-image-bootstrap') return 'invalid'
      return inputs[name] || ''
    })
    await run()
    expect(core.setFailed).not.toHaveBeenCalled()
    expect(core.setOutput).toHaveBeenCalledWith('channels', 'true')
  })

  test.each([
    ['non-default branch', 'refs/heads/feature', 'workflow_dispatch', '[]', '', 'Shared-image publication requires the default branch'],
    ['force on push', 'refs/heads/main', 'push', '["posthog-cloud/dw-metadata"]', '', 'Force and bootstrap require an authorized manual default-branch invocation'],
    ['bootstrap on push', 'refs/heads/main', 'push', '[]', JSON.stringify({channel: 'posthog-cloud/dw-metadata', revision: 'a'.repeat(40), digest: 'sha256:' + 'b'.repeat(64)}), 'Force and bootstrap require an authorized manual default-branch invocation']
  ])('rejects publish for %s before running a command', async (_name, ref, eventName, force, bootstrap, error) => {
    const environment = {...process.env}
    const scratch = mkdtempSync(path.join(tmpdir(), 'shared-image-entry-'))
    try {
      const event = path.join(scratch, 'event.json')
      writeFileSync(event, JSON.stringify({repository: {default_branch: 'main'}}))
      process.env.GITHUB_EVENT_PATH = event
      process.env.GITHUB_REF = ref
      process.env.GITHUB_EVENT_NAME = eventName
      process.env.GITHUB_SHA = 'a'.repeat(40)
      jest.mocked(command).mockClear()
      const publishInputs: Record<string, string> = {
        ...inputs, 'shared-image-operation': 'publish', 'shared-image-force': force, 'shared-image-bootstrap': bootstrap,
        'shared-image-budgets': JSON.stringify({fetchMs: 30000, comparisonMs: 30000, maxBuffer: 1024, registryMs: 30000,
          copySeconds: 1, readbackSeconds: 1, concurrency: 1, channelMs: 60000, totalMs: 120000})
      }
      jest.mocked(core.getInput).mockImplementation(name => publishInputs[name] || '')
      await run()
      expect(command).not.toHaveBeenCalled()
      expect(core.setFailed).toHaveBeenCalledWith(error)
      expect(core.setOutput).not.toHaveBeenCalled()
    } finally {
      process.env = environment
      rmSync(scratch, {recursive: true, force: true})
    }
  })

})
