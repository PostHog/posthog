import {readFileSync} from 'fs'
import * as path from 'path'
import * as yaml from 'js-yaml'
import {ChangeStatus, Filter, Paths, POLICY_PATH, bindChannels, loadPolicy, policyDigest, serializePolicy} from '../src/shared-image'
import {channelRegistryBudgetMs} from '../src/shared-image-publisher'
import {copyAttemptSeconds, publishTimeoutMs, readTimeoutMs} from '../src/shared-image-registry'

const destination = {repository: 'posthog-temporal-workers/data-warehouse-metadata'}
const nodeDestination = {repository: 'posthog-node-workers/consumer'}
const source = 'posthog-cloud'
const nodeSource = 'posthog-node'
const fixture = readFileSync(path.join(__dirname, '../../paths-filter/__tests__/fixtures/shared-image-policy.yaml'), 'utf8')
const twoImageFixture = (nodeChannels: Record<string, {repository: string; filter: string}> = {'dw-metadata': {repository: nodeDestination.repository, filter: 'nodeWorker'}}): string => {
  const document = yaml.load(fixture) as {version: number; filters: Record<string, unknown>; images: Record<string, {channels: Record<string, unknown>}>}
  document.filters.nodeWorker = ['nodejs/**']
  document.images[nodeSource] = {channels: nodeChannels}
  return yaml.dump(document)
}
const literal = JSON.parse(readFileSync(path.join(__dirname, 'fixtures/shared-image-fingerprints.json'), 'utf8')) as
  {paths: Paths; bytes: string; sha256: string}[]
describe('shared-image publication bindings and fingerprints', () => {
  test('binds every channel of the committed policy', () => {
    const repositoryRoot = path.join(__dirname, '../../../..')
    const policy = loadPolicy(readFileSync(path.join(repositoryRoot, POLICY_PATH), 'utf8'))
    const workflowPath = '.github/workflows/container-images-cd.yml'
    const workflow = yaml.load(readFileSync(path.join(repositoryRoot, workflowPath), 'utf8')) as {
      env?: Record<string, string>
      jobs: {
        shared_image_channels: {
          env?: Record<string, string>
          'timeout-minutes'?: number
          steps: {id?: string; uses?: string; env?: Record<string, string>; 'timeout-minutes'?: number; with?: Record<string, string | number | boolean>}[]
        }
      }
    }
    const job = workflow.jobs.shared_image_channels
    const workflowRepository = workflow.env?.ECR_REPOSITORY
    if (typeof workflowRepository !== 'string') throw new Error(`Missing env.ECR_REPOSITORY in ${workflowPath}`)
    const actionSteps = job.steps.filter(step => step.uses === './.github/actions/shared-image-releases')
    const inspect = actionSteps.find(step => (step.with?.['shared-image-operation'] ?? 'inspect') === 'inspect')
    const publish = actionSteps.find(step => step.with?.['shared-image-operation'] === 'publish')
    expect(actionSteps).toHaveLength(2)
    expect(job.env?.ECR_REPOSITORY).toBeUndefined()
    expect(inspect?.env?.ECR_REPOSITORY).toBeUndefined()
    expect(publish?.env?.ECR_REPOSITORY).toBeUndefined()
    expect(inspect?.with?.['shared-image-repository']).toBe('${{ env.ECR_REPOSITORY }}')
    expect(publish?.with?.['shared-image-repository']).toBe('${{ env.ECR_REPOSITORY }}')

    const committedImages = ['posthog-cloud']
    expect(Object.keys(policy.images).sort()).toEqual([...committedImages].sort())
    expect(committedImages).toContain(workflowRepository)
    const channels = policy.images[workflowRepository].channels
    const bindings = bindChannels(policy, workflowRepository)[workflowRepository]
    expect(Object.keys(bindings).sort()).toEqual(Object.keys(channels).sort())
    const base = policy.filters.sharedWorkerBase
    const witnesses = [
      '.dockerignore', 'Dockerfile', 'uv.lock',
      'tools/hogli/pyproject.toml', 'packages/owners-yaml/pyproject.toml', 'packages/owners-yaml/README.md',
      'packages/personhog-proto/pyproject.toml',
      'posthog/management/commands/migrate.py', 'posthog/management/commands/migrate_clickhouse.py',
      'posthog/migrations/0001_initial.py', 'posthog/clickhouse/migrations/0001_initial.py',
      'products/access_control/backend/migrations/0001_initial.py'
    ]
    const files = witnesses.map(filename => ({filename, status: ChangeStatus.Modified}))
    for (const [name, channel] of Object.entries(channels)) {
      expect(bindings[name]).toEqual({repository: channel.repository})
      expect({[channel.filter]: policy.filters[channel.filter].slice(0, base.length)}).toEqual({[channel.filter]: base})
      const matched = new Filter(JSON.stringify({channel: policy.filters[channel.filter]})).match(files).channel
      expect({[channel.filter]: matched.map(file => file.filename)}).toEqual({[channel.filter]: witnesses})
    }

    const budgetInput = 'shared-image-budgets'
    const budget = publish?.with?.[budgetInput]
    if (publish === undefined || typeof budget !== 'string') throw new Error(`Missing ${budgetInput} in shared_image_channels`)
    const {fetchMs, comparisonMs, registryMs, copySeconds, readbackSeconds, concurrency, channelMs, totalMs} = JSON.parse(budget) as Record<string, number>
    if (!Number.isSafeInteger(concurrency) || concurrency <= 0) {
      throw new Error(`In ${workflowPath} ${budgetInput} concurrency ${concurrency} must be a positive integer: set concurrency to a positive integer in shared_image_channels`)
    }
    const channelRegistryMs = channelRegistryBudgetMs({registryMs, copySeconds, readbackSeconds})
    if (!(channelRegistryMs <= channelMs)) {
      throw new Error(`Channel registry work (assuming one inventory page, with copy attempts ${copyAttemptSeconds(copySeconds).join('/')}s) can take ${channelRegistryMs} ms, ` +
        `above channelMs ${channelMs}: in ${workflowPath} lower registryMs, copySeconds or readbackSeconds, or raise channelMs`)
    }
    const singleChannelTotalMs = fetchMs + 2 * comparisonMs + channelMs
    if (!(singleChannelTotalMs <= totalMs)) {
      throw new Error(`One channel at its full limit can take ${singleChannelTotalMs} ms (fetchMs + 2 x comparisonMs + channelMs), ` +
        `above totalMs ${totalMs}: in ${workflowPath} lower fetchMs, comparisonMs or channelMs, or raise totalMs and the publish step and job timeout-minutes with it`)
    }
    const stepMinutes = publish['timeout-minutes'] ?? 0
    if (!(stepMinutes * 60000 > totalMs)) {
      throw new Error(`In ${workflowPath} the publish step timeout-minutes ${stepMinutes} (${stepMinutes * 60000} ms) must exceed totalMs ${totalMs}`)
    }
    const stepsMinutes = job.steps.reduce((sum, step) => sum + (step['timeout-minutes'] ?? 0), 0)
    const jobMinutes = job['timeout-minutes'] ?? 0
    if (!(jobMinutes > stepsMinutes)) {
      throw new Error(`In ${workflowPath} the shared_image_channels timeout-minutes ${job['timeout-minutes']} must exceed the sum of its steps' timeout-minutes, ${stepsMinutes}`)
    }
    const CONFIGURE_AWS_CREDENTIALS_DEFAULT_ROLE_DURATION_SECONDS = 3600
    const credentials = job.steps.find(step => step.id === 'shared-image-credentials')
    if (!credentials?.uses?.startsWith('aws-actions/configure-aws-credentials@')) {
      throw new Error(`Missing aws-actions/configure-aws-credentials step shared-image-credentials in ${workflowPath} shared_image_channels`)
    }
    const roleDurationSeconds = Number(credentials.with?.['role-duration-seconds'] ?? CONFIGURE_AWS_CREDENTIALS_DEFAULT_ROLE_DURATION_SECONDS)
    if (!(jobMinutes * 60 < roleDurationSeconds)) {
      throw new Error(`In ${workflowPath} the shared_image_channels timeout-minutes ${jobMinutes} (${jobMinutes * 60} s) must stay below the assumed role session of ${roleDurationSeconds} s`)
    }
  })

  test.each([
    ['prototype build', fixture.replace('posthog-cloud:', '__proto__:'), 'images.__proto__: invalid ECR repository path'],
    ['empty image key', fixture.replace('posthog-cloud:', '"":'), 'images.: invalid ECR repository path'],
    ['traversal image key', fixture.replace('posthog-cloud:', '"../../outside":'), `images.${'../../outside'}: invalid ECR repository path`],
    ['uppercase image key', fixture.replace('posthog-cloud:', 'UPPER/image:'), 'images.UPPER/image: invalid ECR repository path'],
    ['tagged image key', fixture.replace('posthog-cloud:', 'registry.example.com/image:tag:'), 'invalid ECR repository path'],
    ['duplicate channel', fixture + '\n      another:\n        repository: posthog-temporal-workers/data-warehouse-metadata\n        filter: metadataAlias\n', 'conflicting destination'],
    ['source destination', fixture.replace(destination.repository, source), 'destination conflicts with source build repository'],
    ...['UPPER/image', 'registry.example.com/image:tag', '/image', 'image/', 'a', 'a'.repeat(257), 'image///name', 'image@digest', 'image___name'].map(repository =>
      [repository, fixture.replace(destination.repository, repository), 'invalid ECR repository path'])
  ])('rejects %s offline', (_name, text, message) => {
    const authored = yaml.load(text) as {images: Record<string, unknown>}
    expect(Object.keys(authored.images)).toHaveLength(1)
    expect(() => bindChannels(loadPolicy(text), source)).toThrow(message)
  })

  test('binds only the requested image in a two-image policy, including shared channel names', () => {
    const policy = loadPolicy(twoImageFixture())
    expect(bindChannels(policy, source)).toEqual({[source]: {'dw-metadata': destination}})
    expect(bindChannels(policy, nodeSource)).toEqual({[nodeSource]: {'dw-metadata': nodeDestination}})
    const emptyOwn = loadPolicy(twoImageFixture())
    emptyOwn.images[source].channels = {}
    expect(bindChannels(emptyOwn, source)).toEqual({[source]: {}})
  })

  test('rejects a build repository the policy does not name', () => {
    const unknownBuild = loadPolicy(fixture.replace('posthog-cloud:', 'unknown-image:'))
    expect(() => bindChannels(unknownBuild, source)).toThrow(`Unknown source build repository: ${source}`)
    expect(() => bindChannels(loadPolicy(twoImageFixture()), 'unlisted-image')).toThrow('Unknown source build repository: unlisted-image')
  })

  test.each(['__proto__', '', '../escape', 'UPPER/image', 'registry.example.com/image:tag', 'toString', 'a', 'a'.repeat(257)])(
    'rejects invalid source build repository %s', invalidSource => {
      expect(() => bindChannels(loadPolicy(fixture), invalidSource)).toThrow(`Invalid source build repository: ${invalidSource}`)
    }
  )

  test('keeps prototype-named and namespaced valid ECR image keys safe on null-prototype maps', () => {
    const normal = loadPolicy(fixture)
    expect(() => bindChannels(normal, 'constructor')).toThrow('Unknown source build repository: constructor')

    const constructorPolicy = loadPolicy(fixture.replace('posthog-cloud:', 'constructor:'))
    expect(Object.getPrototypeOf(constructorPolicy.images)).toBeNull()
    const resolvedConstructor = bindChannels(constructorPolicy, 'constructor')
    expect(Object.getPrototypeOf(resolvedConstructor)).toBeNull()
    expect(Object.prototype.hasOwnProperty.call(resolvedConstructor, 'constructor')).toBe(true)
    expect(resolvedConstructor.constructor).toEqual({'dw-metadata': destination})

    const namespaced = loadPolicy(fixture.replace('posthog-cloud:', 'posthog/node:'))
    expect(bindChannels(namespaced, 'posthog/node')).toEqual({'posthog/node': {'dw-metadata': destination}})
  })

  test.each([
    ['cross-image duplicate destination while building first image', twoImageFixture({consumer: {repository: destination.repository, filter: 'nodeWorker'}}), source, 'images.posthog-node.channels.consumer: conflicting destination'],
    ['cross-image duplicate destination while building second image', twoImageFixture({consumer: {repository: destination.repository, filter: 'nodeWorker'}}), nodeSource, 'images.posthog-node.channels.consumer: conflicting destination'],
    ['cross-image duplicate destination while building unlisted image', twoImageFixture({consumer: {repository: destination.repository, filter: 'nodeWorker'}}), 'unlisted-image', 'images.posthog-node.channels.consumer: conflicting destination'],
    ['channel destination equal to another image key', twoImageFixture({consumer: {repository: source, filter: 'nodeWorker'}}), source, 'images.posthog-node.channels.consumer: destination conflicts with source build repository'],
    ['own channel destination equal to second image key', twoImageFixture().replace(destination.repository, nodeSource), source, 'images.posthog-cloud.channels.dw-metadata: destination conflicts with source build repository'],
    ['channel destination equal to unlisted build repository', twoImageFixture({consumer: {repository: 'unlisted-image', filter: 'nodeWorker'}}), 'unlisted-image', 'images.posthog-node.channels.consumer: destination conflicts with source build repository']
  ])('validates whole policy across images for %s', (_name, text, buildRepository, message) => {
    expect(() => bindChannels(loadPolicy(text), buildRepository)).toThrow(message)
  })

  test.each(['dw-metadata', '__proto__'])('preserves authored channel key %s', name => {
    const policy = loadPolicy(fixture)
    policy.images[source].channels = Object.fromEntries([[name, policy.images[source].channels['dw-metadata']]])
    const resolved = bindChannels(policy, source)
    expect(Object.keys(resolved[source])).toEqual([name])
    expect(Object.prototype.hasOwnProperty.call(resolved[source], name)).toBe(true)
    expect(resolved[source][name]).toEqual(destination)
  })

  test.each(['workers/name_part', 'workers/name-part', 'workers/name.part'])('accepts ECR repository %s without a map', repository => {
    expect(bindChannels(loadPolicy(fixture.replace(destination.repository, repository)), source)).toEqual({
      [source]: {'dw-metadata': {repository}}
    })
  })

  test.each(literal)('fingerprints literal canonical bytes $sha256', vector => {
    expect(serializePolicy(vector.paths)).toBe(vector.bytes)
    expect(policyDigest(vector.paths)).toBe(vector.sha256)
    if (vector.paths.length > 1) expect(policyDigest([...vector.paths].reverse())).not.toBe(vector.sha256)
  })

  test('canonicalizes status-object keys without sorting the path or status-value arrays', () => {
    expect(serializePolicy([{modified: 'b', added: ['c', 'a']}])).toBe('{"paths":[{"added":["c","a"],"modified":"b"}],"version":1}')
    const policy = loadPolicy(fixture)
    expect(policyDigest(policy.filters.metadataAlias)).toBe(policyDigest(policy.filters.dataWarehouseMetadata))
  })

  test('derives copy attempts and channel registry budget bounds', () => {
    expect(copyAttemptSeconds(1)).toEqual([1, 1])
    expect(copyAttemptSeconds(3)).toEqual([2, 3])
    expect(copyAttemptSeconds(120)).toEqual([60, 120])
    expect(copyAttemptSeconds(121)).toEqual([61, 121])
    expect(readTimeoutMs({readbackSeconds: 30})).toBe(45000)
    expect(publishTimeoutMs(60, 30)).toBe(105000)
    expect(publishTimeoutMs(120, 30)).toBe(165000)
    expect(channelRegistryBudgetMs({registryMs: 15000, copySeconds: 120, readbackSeconds: 30})).toBe(360000)
  })

})
