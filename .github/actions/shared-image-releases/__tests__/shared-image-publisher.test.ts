import {execFileSync} from 'child_process'
import {mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync, chmodSync, existsSync} from 'fs'
import {tmpdir} from 'os'
import * as path from 'path'
import {createHash} from 'crypto'
import * as yaml from 'js-yaml'
import {command, CommandOptions} from '../src/shared-image-command'
import {ReleaseRegistry} from '../src/shared-image-registry'
import {SourceHistory} from '../src/shared-image-history'
import {Bootstrap, channelKeys, channelRegistryBudgetMs, publishChannels, PublisherOptions, validateRequests} from '../src/shared-image-publisher'
import {CANONICAL_SOURCE_REPOSITORY, loadPolicy, POLICY_PATH, policyDigest} from '../src/shared-image'

jest.mock('../src/shared-image-command')
const external = command as jest.MockedFunction<typeof command>
let repo: string
let options: PublisherOptions
let tags: Map<string, Map<string, string>>
let untagged: Map<string, Set<string>>
let manifests: Map<string, string>
let base: string
const git = (...args: string[]): string => execFileSync('git', ['-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false', ...args], {
  cwd: repo, encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe']
}).trim()
const put = (name: string, text: string): void => {
  mkdirSync(path.dirname(path.join(repo, name)), {recursive: true})
  writeFileSync(path.join(repo, name), text)
}
const commit = (): string => { git('add', '-A'); git('commit', '--allow-empty', '-m', 'fixture'); return git('rev-parse', 'HEAD') }
const policy = (paths = ['worker/**'], extra: Record<string, unknown> = {}): string => yaml.dump({
  version: 1, filters: {worker: paths, other: ['other/**']},
  images: {'posthog-cloud': {channels: {worker: {repository: 'workers/worker', filter: 'worker', ...extra},
    other: {repository: 'workers/other', filter: 'other'}}}}
})
const channelPolicy = (names: string[]): void => {
  const configured = loadPolicy(policy())
  configured.images['posthog-cloud'].channels = Object.fromEntries(names.map(name => [name, {repository: `workers/${name}`, filter: 'worker'}]))
  put(POLICY_PATH, yaml.dump(configured))
}
const twoImagePolicy = (
  cloudPaths = ['worker/**'],
  cloudExtra: Record<string, unknown> = {},
  nodePaths = ['node/**'],
  nodeChannels: Record<string, {repository: string; filter: string; bootstrapPolicyDigest?: string}> = {
    worker: {repository: 'node-workers/worker', filter: 'nodeWorker'},
    extra: {repository: 'node-workers/extra', filter: 'nodeExtra'}
  }
): string => {
  const configured = loadPolicy(policy(cloudPaths, cloudExtra))
  configured.filters.nodeWorker = nodePaths
  configured.filters.nodeExtra = ['node-extra/**']
  configured.images['posthog-node'] = {channels: nodeChannels}
  return yaml.dump(configured)
}
const image = (revision: string, source = `https://github.com/${CANONICAL_SOURCE_REPOSITORY}`, marker = ''): string => {
  const raw = JSON.stringify({schemaVersion: 2, annotations: {'org.opencontainers.image.revision': revision, 'org.opencontainers.image.source': source}, ...(marker ? {marker} : {})})
  const digest = `sha256:${createHash('sha256').update(raw).digest('hex')}`
  manifests.set(digest, raw)
  return digest
}
const alias = (revision: string): string => `r${git('rev-list', '--first-parent', '--count', revision).padStart(12, '0')}-${revision.slice(0, 6)}`
const build = (): void => {
  options.revision = git('rev-parse', 'HEAD')
  options.digest = image(options.revision)
  options.alias = alias(options.revision)
}
const seed = (revision: string): void => {
  const digest = image(revision)
  for (const repository of ['workers/worker', 'workers/other']) tags.get(repository)?.set(alias(revision), digest)
}
const refuseSpent = (executable: string, configuration: CommandOptions): void => {
  if (configuration.timeoutMs <= 0) throw new Error(`${executable}: budget exhausted`)
}
const invoke = async (executable: string, args: string[], configuration: CommandOptions): Promise<string> => {
  if (executable === 'git') return jest.requireActual<typeof import('../src/shared-image-command')>('../src/shared-image-command').command('git', args, configuration)
  refuseSpent(executable, configuration)
  if (executable === 'aws') {
    if (args[args.indexOf('--registry-id') + 1] !== '123456789012') throw new Error('Unexpected fixture registry ID')
    const repository = args[args.indexOf('--repository-name') + 1]
    const entries = tags.get(repository) ?? new Map<string, string>()
    if (args[1] === 'list-images') {
      const all = [
        ...(args.includes('tagStatus=TAGGED') ? [] : Array.from(untagged.get(repository) ?? [], imageDigest => ({imageDigest}))),
        ...[...entries].map(([imageTag, imageDigest]) => ({imageTag, imageDigest}))
      ]
      const offset = args.includes('--next-token') ? Number(args[args.indexOf('--next-token') + 1]) : 0
      return JSON.stringify({imageIds: all.slice(offset, offset + 1), ...(offset + 1 < all.length ? {nextToken: String(offset + 1)} : {})})
    }
    const tag = args.find(argument => argument.startsWith('imageTag='))?.slice(9) ?? ''
    return entries.get(tag) ?? 'None'
  }
  if (executable === 'client') {
    const digest = args[2].split('@')[1]
    const raw = manifests.get(digest)
    if (!raw) throw new Error('missing source image')
    return raw
  }
  if (executable === 'helper') {
    const env = configuration.env ?? {}
    const entries = tags.get(env.ECR_REPO ?? '') as Map<string, string>
    const existing = entries.get(env.ORDERED_ALIAS ?? '')
    if (args[1] === 'read') {
      const outcome = !existing ? 'absent' : existing === env.EXPECTED_DIGEST ? 'present-at-expected-digest' : 'integrity-mismatch'
      writeFileSync(env.GITHUB_OUTPUT ?? '', `outcome=${outcome}\n`)
      return existing ?? 'None'
    }
    const outcome = existing && existing !== env.EXPECTED_DIGEST ? 'integrity-mismatch' : 'present-at-expected-digest'
    if (outcome === 'present-at-expected-digest') entries.set(env.ORDERED_ALIAS ?? '', env.EXPECTED_DIGEST ?? '')
    writeFileSync(env.GITHUB_OUTPUT ?? '', `outcome=${outcome}\n`)
    return ''
  }
  throw new Error(`Unexpected external command: ${executable}`)
}
const hold = (executable: string, configuration: CommandOptions, release: Promise<unknown>): Promise<void> => new Promise((resolve, reject) => {
  refuseSpent(executable, configuration)
  const timer = setTimeout(() => reject(new Error(`${executable}: timed out`)), configuration.timeoutMs)
  void release.then(() => { clearTimeout(timer); resolve() })
})
const latch = (): {done: Promise<void>; release: () => void} => {
  let release = (): void => undefined
  const done = new Promise<void>(resolve => { release = resolve })
  return {done, release}
}
const controlTime = (): void => { jest.useFakeTimers({doNotFake: ['nextTick', 'setImmediate', 'clearImmediate', 'queueMicrotask']}) }
const MULTI_PUBLISH_TIMEOUT_MS = 30000
const expectSourceVerifiedBeforePublish = (digest: string, destinationRepository: string): void => {
  const calls = external.mock.calls
  const verified = calls.findIndex(([executable, args]) =>
    executable === 'client' && args[0] === 'manifest' && args[1] === 'get' &&
    args[2] === `${options.registry}/${options.repository}@${digest}`
  )
  const published = calls.findIndex(([executable, args, configuration]) =>
    executable === 'helper' && args[1] === 'publish' && configuration.env?.ECR_REPO === destinationRepository
  )
  expect(verified).toBeGreaterThanOrEqual(0)
  expect(verified).toBeLessThan(published)
}

beforeEach(() => {
  repo = mkdtempSync(path.join(tmpdir(), 'shared-image-publisher-'))
  git('init', '-b', 'main'); git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.invalid')
  tags = new Map(['workers/worker', 'workers/other'].map(repository => [repository, new Map<string, string>()]))
  untagged = new Map([...tags.keys()].map(repository => [repository, new Set<string>()]))
  manifests = new Map()
  options = {
    cwd: repo, revision: '', digest: '', alias: '', force: [],
    repository: 'posthog-cloud', registry: '123456789012.dkr.ecr.us-east-1.amazonaws.com',
    budgets: {fetchMs: 30000, comparisonMs: 30000, maxBuffer: 1024 * 1024, registryMs: 30000, copySeconds: 1,
      readbackSeconds: 1, concurrency: 2, channelMs: 60000, totalMs: 120000},
    regctl: 'regctl', helper: 'helper', evidence: path.join(repo, 'evidence')
  }
  put(POLICY_PATH, policy()); put('worker/run.py', 'base'); base = commit(); seed(base)
  external.mockReset().mockImplementation(invoke)
})
afterEach(() => { jest.useRealTimers(); rmSync(repo, {recursive: true, force: true}) })

describe('shared-image publication', () => {
  test('historical policy reads preserve literal YAML bytes and accept executable regular files', async () => {
    const text = 'version: 1\nimages:\n  posthog-cloud:\n    channels:\n      worker:\n        repository: workers/worker\n        filter: worker\nfilters:\n  worker:\n    - |+\n      worker/**\n\n\n'
    put(POLICY_PATH, text)
    git('add', '-A'); git('update-index', '--chmod=+x', POLICY_PATH); git('commit', '-m', 'policy bytes')
    const current = await new SourceHistory(repo, {...options.budgets, retryDelaysMs: [0, 0]}).current(git('rev-parse', 'HEAD'))
    expect(current.filters.worker).toEqual(['worker/**\n\n\n'])
    expect(policyDigest(current.filters.worker)).toBe(policyDigest(loadPolicy(text).filters.worker))
  })

  test.each([true, false])('unpublished relevant changes recover after build success=%s', async success => {
    put('worker/run.py', 'relevant'); commit(); build()
    const firstDigest = options.digest
    const firstAlias = options.alias
    if (success) expect((await publishChannels(options)).find(result => result.channel.endsWith('/worker'))?.decision).toBe('published')
    else expect(tags.get('workers/worker')!.has(firstAlias)).toBe(false)
    put('unrelated.txt', 'unrelated'); commit(); build()
    const results = await publishChannels(options)
    expect(results.find(result => result.channel.endsWith('/worker'))?.decision).toBe(success ? 'unchanged' : 'published')
    expect(results.find(result => result.channel.endsWith('/other'))?.decision).toBe('unchanged')
    expect(tags.get('workers/worker')?.get(success ? firstAlias : options.alias)).toBe(success ? firstDigest : options.digest)
  })

  test.each(['reverted policy', 'merged policy', 'destination rebind'])('%s affects only the selected channel', async mode => {
    if (mode === 'destination rebind') {
      tags.set('workers/rebound', new Map([[alias(base), image(base)]]))
      const changed = loadPolicy(policy())
      changed.images['posthog-cloud'].channels.worker.repository = 'workers/rebound'
      put(POLICY_PATH, yaml.dump(changed)); commit(); build()
      expect(await publishChannels(options)).toEqual(expect.arrayContaining([
        expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'blocked', reason: expect.stringContaining('historical destination changed')}),
        expect.objectContaining({channel: 'posthog-cloud/other', decision: 'unchanged'})
      ]))
      return
    }
    if (mode === 'merged policy') git('checkout', '-b', 'policy-change', base)
    put(POLICY_PATH, policy(['worker/**', 'dependency/**'])); commit()
    if (mode === 'merged policy') {
      git('checkout', 'main'); put('unrelated.txt', 'main'); commit()
      git('merge', '--no-ff', 'policy-change', '-m', 'merge policy')
    } else {
      put(POLICY_PATH, policy()); commit()
    }
    build()
    expect(await publishChannels(options)).toEqual(expect.arrayContaining([
      expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'published'}),
      expect.objectContaining({channel: 'posthog-cloud/other', decision: 'unchanged'})
    ]))
  })

  test.each(['wrong source', 'wrong revision', 'corrupt manifest bytes'])('explicit force preserves source identity: %s', async mode => {
    put('unrelated.txt', 'unrelated'); commit(); build(); options.force = ['posthog-cloud/worker']
    if (mode === 'wrong source') options.digest = image(options.revision, 'https://example.invalid/wrong')
    if (mode === 'wrong revision') options.digest = image(base)
    if (mode === 'corrupt manifest bytes') manifests.set(options.digest, JSON.stringify({...JSON.parse(manifests.get(options.digest)!), marker: 'tampered bytes'}))
    expect((await publishChannels(options)).find(result => result.channel.endsWith('/worker'))).toMatchObject({
      decision: 'blocked', reason: expect.stringContaining(mode === 'wrong source' ? 'canonical' : mode === 'wrong revision' ? 'Image revision differs' : 'Manifest digest mismatch')
    })
    expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
    build()
    expect((await publishChannels(options)).find(result => result.channel.endsWith('/worker'))).toMatchObject({decision: 'published'})
    options.force = ['posthog-cloud/missing']
    await expect(publishChannels(options)).rejects.toThrow(/configured channel/)
    const loaded = loadPolicy(policy())
    expect(() => validateRequests(loaded, '*', undefined, channelKeys(loaded))).toThrow()
  })

  test.each(['same digest', 'different digest', 'slow read'])('equal-revision rerun with %s preserves exact publication identity', async mode => {
    put('worker/run.py', 'relevant'); commit(); build(); seed(options.revision)
    const existing = options.digest
    let elapsedMs = 0
    if (mode === 'slow read') {
      options.budgets.registryMs = 1
      options.budgets.readbackSeconds = 5
      options.helper = path.resolve(__dirname, '../../../scripts/ordered-image-release.sh')
      put('shims/aws', '#!/usr/bin/env bash\nfor ((i=0; i<5000; i++)); do :; done\nprintf "%s\\n" "$EXPECTED_DIGEST"\n')
      put('shims/timeout', '#!/usr/bin/env bash\n[[ "$1" = --foreground && "$2" = --kill-after=5s && "$3" = "${READBACK_TIMEOUT_SECONDS}s" ]] || exit 64\nshift 3\nexec "$@"\n')
      for (const name of ['aws', 'timeout']) chmodSync(path.join(repo, 'shims', name), 0o755)
      external.mockImplementation(async (exe, args, config) => {
        if (exe === 'helper' && args[1] === 'read' && config.env?.ECR_REPO === 'workers/worker') {
          expect(config.timeoutMs).toBe((options.budgets.readbackSeconds + 15) * 1000)
          const started = performance.now()
          const result = await jest.requireActual<typeof import('../src/shared-image-command')>('../src/shared-image-command').command(exe, args, {
            ...config, env: {...config.env, PATH: `${path.join(repo, 'shims')}:${process.env.PATH}`}
          })
          elapsedMs = performance.now() - started
          return result
        }
        return invoke(exe, args, config)
      })
    }
    if (mode === 'different digest') options.digest = image(options.revision, `https://github.com/${CANONICAL_SOURCE_REPOSITORY}`, 'different build')
    expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))).toEqual({
      channel: 'posthog-cloud/worker', decision: mode === 'different digest' ? 'blocked' : 'present',
      outcome: mode === 'different digest' ? 'integrity-mismatch' : 'present-at-expected-digest', tag: options.alias, digest: options.digest
    })
    expect(tags.get('workers/worker')!.get(options.alias)).toBe(existing)
    if (mode === 'slow read') {
      expect(elapsedMs).toBeGreaterThan(options.budgets.registryMs)
      expect(elapsedMs).toBeLessThan(options.budgets.readbackSeconds * 1000)
    }
  })

  test.each(['invalid revision', 'ordinal mismatch', 'second parent', 'higher second parent', 'missing history', 'older build'])('frontier handles %s explicitly', async mode => {
    put('worker/run.py', 'relevant'); const head = commit(); build()
    const entries = tags.get('workers/worker')!
    entries.clear()
    if (mode === 'invalid revision') entries.set('r000000000002-abcdef', image('abcdef'))
    if (mode === 'ordinal mismatch') entries.set(`r000000000099-${base.slice(0, 6)}`, image(base))
    if (mode === 'missing history') entries.set('r000000000002-ffffff', image('f'.repeat(40)))
    if (mode === 'second parent' || mode === 'higher second parent') {
      git('checkout', '-b', 'feature', base)
      let second = base
      for (let index = 0; index < (mode === 'higher second parent' ? 3 : 1); index++) {
        put('feature.txt', `feature ${index}`); second = commit()
      }
      git('checkout', 'main'); git('merge', '--no-ff', 'feature', '-m', 'merge'); build()
      entries.set(alias(second), image(second))
    }
    if (mode === 'older build') {
      entries.set(alias(head), image(head)); git('checkout', '--detach', base); build()
    }
    const result = (await publishChannels(options)).find(row => row.channel.endsWith('/worker'))
    expect(result?.decision).toBe(mode === 'older build' ? 'older-revision' : 'blocked')
  })

  test('pagination selects the maximum, filters suffixes and cannot regress concurrent greater aliases', async () => {
    put('worker/run.py', 'one'); const first = commit(); seed(first)
    put('unrelated.txt', 'two'); commit(); build()
    tags.get('workers/worker')!.set('r999999999999-ffffff-extra', image(base))
    const result = await publishChannels(options)
    expect(result.find(row => row.channel.endsWith('/worker'))?.decision).toBe('unchanged')
    const saved = options.alias
    options.force = ['posthog-cloud/worker']; await publishChannels(options)
    git('checkout', '--detach', first); build(); await publishChannels(options)
    expect([...tags.get('workers/worker')!.keys()].filter(tag => /^r\d{12}-[a-f0-9]{6}$/.test(tag)).sort().pop()).toBe(saved)
    const listings = external.mock.calls.filter(([executable, args]) => executable === 'aws' && args[1] === 'list-images').map(([, args]) => args)
    expect(listings.some(args => args.includes('--next-token'))).toBe(true)
    expect(listings.filter(args => args[args.indexOf('--filter') + 1] !== 'tagStatus=TAGGED')).toEqual([])
  })

  test.each([
    ['RepositoryNotFoundException', 'missing'],
    ['AccessDeniedException', 'denied'],
    ['AccessDenied', 'denied'],
    ['ServiceUnavailableException', 'unknown']
  ])('frontier access failure %s blocks only its channel as %s', async (failure, classification) => {
    put('worker/run.py', 'relevant'); put('other/file.py', 'relevant'); commit(); build()
    external.mockImplementation(async (exe, args, config) => {
      if (exe === 'aws' && args[1] === 'list-images' && args[args.indexOf('--repository-name') + 1] === 'workers/worker') {
        throw new Error(failure)
      }
      return invoke(exe, args, config)
    })
    const results = await publishChannels(options)
    expect(results).toContainEqual({channel: 'posthog-cloud/worker', decision: 'blocked', reason: expect.stringContaining(`posthog-cloud/worker: Error: workers/worker: ${classification} frontier lookup: Error: ${failure}`)})
    expect(results).toContainEqual(expect.objectContaining({channel: 'posthog-cloud/other', decision: 'published', digest: options.digest}))
    expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
  })

  test.each(['', 'registry.example.com', '123.dkr.ecr.us-east-1.amazonaws.com', 'https://123456789012.dkr.ecr.us-east-1.amazonaws.com', '123456789012.dkr.ecr.us-east-1.amazonaws.com/path'])('rejects registry hostname %s before commands', async registry => {
    build(); options.registry = registry
    await expect(publishChannels(options)).rejects.toThrow('Invalid authenticated ECR registry hostname')
    expect(external).not.toHaveBeenCalled()
  })

  test('one channel failure preserves other eligible attempts and emits no success receipt', async () => {
    put('worker/run.py', 'relevant'); put('other/file.py', 'relevant'); commit(); build()
    external.mockImplementation(async (exe, args, config) => {
      if (exe === 'helper' && args[1] === 'publish' && config.env?.ECR_REPO === 'workers/worker') {
        writeFileSync(config.env.GITHUB_OUTPUT!, 'outcome=absent\n'); return ''
      }
      return invoke(exe, args, config)
    })
    expect(await publishChannels(options)).toEqual(expect.arrayContaining([
      expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'blocked', outcome: 'absent', reason: 'attempt 1 (absent)\nattempt 2 (absent)'}),
      expect.objectContaining({channel: 'posthog-cloud/other', decision: 'published'})
    ]))
    expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
    external.mockImplementation(invoke)
    expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))).toMatchObject({decision: 'published', outcome: 'present-at-expected-digest'})
  })

  test.each([
    ['absent once', ['absent', 'present'], 'published', 'present-at-expected-digest', 2],
    ['absent twice', ['absent', 'absent'], 'blocked', 'absent', 2],
    ['absent then integrity-mismatch', ['absent', 'integrity-mismatch'], 'blocked', 'integrity-mismatch', 2],
    ['integrity-mismatch', ['integrity-mismatch'], 'blocked', 'integrity-mismatch', 1],
    ['unknown', ['unknown'], 'blocked', 'unknown', 1],
    ['helper threw', ['throw'], 'blocked', 'unknown', 1]
  ])('publish retries only on absent outcome with half then full copy limit: %s', async (_mode, outcomes, decision, outcome, expectedAttempts) => {
    put('worker/run.py', 'relevant'); put('other/file.py', 'relevant'); commit(); build()
    Object.assign(options.budgets, {copySeconds: 120, readbackSeconds: 30, channelMs: 360000, totalMs: 1560000})
    const expectedCopySeconds = [60, 120].slice(0, expectedAttempts)
    let attempts = 0
    const outputs: string[] = []
    const copyTimeouts: string[] = []
    const helperTimeouts: number[] = []
    external.mockImplementation(async (exe, args, config) => {
      if (exe === 'helper' && args[1] === 'publish' && config.env?.ECR_REPO === 'workers/worker') {
        outputs.push(config.env.GITHUB_OUTPUT ?? '')
        copyTimeouts.push(config.env.COPY_TIMEOUT_SECONDS ?? '')
        helperTimeouts.push(config.timeoutMs)
        const current = outcomes[attempts++] ?? 'absent'
        if (current === 'throw') throw new Error('attempt 1 helper crashed')
        if (current === 'present') return invoke(exe, args, config)
        writeFileSync(config.env.GITHUB_OUTPUT!, `outcome=${current}\n`)
        config.onStderr?.(`attempt ${attempts} ${current}\n`)
        return ''
      }
      return invoke(exe, args, config)
    })
    const stderr = jest.spyOn(process.stderr, 'write').mockImplementation(() => true)
    try {
      const results = await publishChannels(options)
      expect(attempts).toBe(expectedAttempts)
      expect(copyTimeouts).toEqual(expectedCopySeconds.map(String))
      expect(helperTimeouts).toEqual([105000, 165000].slice(0, expectedAttempts))
      expect(new Set(outputs).size).toBe(expectedAttempts)
      const workerRow = results.find(row => row.channel === 'posthog-cloud/worker')
      expect(workerRow).toEqual(expect.objectContaining({
        channel: 'posthog-cloud/worker', decision, outcome,
        ...(decision === 'blocked' ? {
          reason: expectedAttempts === 2
            ? `attempt 1 (absent): attempt 1 absent\nattempt 2 (${outcome}): attempt 2 ${outcome}`
            : expect.stringContaining(outcomes[0] === 'throw' ? 'attempt 1 helper crashed' : `attempt 1 ${outcome}`)
        } : {})
      }))
      if (decision === 'published') expect(workerRow?.reason).toBeUndefined()
      expect(results).toContainEqual(expect.objectContaining({channel: 'posthog-cloud/other', decision: 'published'}))
      expect(tags.get('workers/worker')!.has(options.alias)).toBe(decision === 'published')
    } finally { stderr.mockRestore() }
  })

  test('persistent absent failures stay blocked inside the raised channel allowance and unblock the next channel', async () => {
    put('worker/run.py', 'relevant'); put('other/file.py', 'relevant'); commit(); build()
    Object.assign(options.budgets, {concurrency: 1, registryMs: 15000, copySeconds: 120, readbackSeconds: 30, channelMs: 360000, totalMs: 1560000})
    const copyTimeouts: string[] = []
    const workerRegistryTimeouts: number[] = []
    let otherStartedAt: number | undefined
    external.mockImplementation(async (exe, args, config) => {
      refuseSpent(exe, config)
      if (exe === 'aws' && args[1] === 'list-images' && args[args.indexOf('--repository-name') + 1] === 'workers/other') {
        otherStartedAt = Date.now()
      }
      if (otherStartedAt === undefined) {
        if (exe !== 'git') workerRegistryTimeouts.push(config.timeoutMs)
        if (exe === 'aws' || exe === 'client') jest.advanceTimersByTime(15000)
        if (exe === 'helper' && args[1] === 'read') jest.advanceTimersByTime(45000)
      }
      if (exe === 'helper' && args[1] === 'publish' && config.env?.ECR_REPO === 'workers/worker') {
        const seconds = Number(config.env.COPY_TIMEOUT_SECONDS)
        copyTimeouts.push(config.env.COPY_TIMEOUT_SECONDS ?? '')
        jest.advanceTimersByTime((seconds + options.budgets.readbackSeconds) * 1000)
        writeFileSync(config.env.GITHUB_OUTPUT!, 'outcome=absent\n')
        config.onStderr?.(`timed out after ${seconds}s\n`)
        return ''
      }
      return invoke(exe, args, config)
    })
    const stderr = jest.spyOn(process.stderr, 'write').mockImplementation(() => true)
    controlTime()
    try {
      const startedAt = Date.now()
      const results = await publishChannels(options)
      expect(workerRegistryTimeouts.reduce((sum, timeoutMs) => sum + timeoutMs, 0)).toBe(channelRegistryBudgetMs(options.budgets))
      expect(copyTimeouts).toEqual(['60', '120'])
      expect(otherStartedAt).toBe(startedAt + 330000)
      expect(otherStartedAt! - startedAt).toBeGreaterThan(300000)
      expect(otherStartedAt! - startedAt).toBeLessThan(options.budgets.channelMs)
      expect(results).toContainEqual(expect.objectContaining({
        channel: 'posthog-cloud/worker', decision: 'blocked', outcome: 'absent',
        reason: 'attempt 1 (absent): timed out after 60s\nattempt 2 (absent): timed out after 120s'
      }))
      expect(results).toContainEqual(expect.objectContaining({channel: 'posthog-cloud/other', decision: 'published'}))
      expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
    } finally { stderr.mockRestore() }
  })

  test('ReleaseRegistry.publish skips retry and preserves absent diagnostic when deadline is reached', async () => {
    controlTime()
    const deadline = Date.now() + 1000
    const registry = new ReleaseRegistry(repo, options.regctl, options.helper, options.budgets, deadline)
    const source = {repository: options.repository, registry: options.registry}
    const destination = {registry: options.registry, repository: 'workers/worker'}
    let attempts = 0
    external.mockImplementation(async (exe, args, config) => {
      refuseSpent(exe, config)
      if (exe === 'helper' && args[1] === 'publish') {
        attempts++
        jest.advanceTimersByTime(1000)
        writeFileSync(config.env!.GITHUB_OUTPUT!, 'outcome=absent\n')
        config.onStderr?.('attempt 1 absent diagnostic\n')
        return ''
      }
      return invoke(exe, args, config)
    })
    const stderr = jest.spyOn(process.stderr, 'write').mockImplementation(() => true)
    try {
      expect(await registry.publish(source, destination, image(base), alias(base))).toEqual({
        outcome: 'absent', reason: 'attempt 1 absent diagnostic'
      })
      expect(attempts).toBe(1)
    } finally { stderr.mockRestore() }
  })

  test('copy retry second attempt is bounded and cut at channel deadline while next channel publishes', async () => {
    put('worker/run.py', 'relevant'); put('other/file.py', 'relevant'); commit(); build()
    const firstAttemptMs = 6000
    Object.assign(options.budgets, {concurrency: 1, channelMs: 10000, copySeconds: 120, readbackSeconds: 30})
    let attempts = 0
    let secondTimeoutMs: number | undefined
    let secondCopySeconds: string | undefined
    let otherStartedAt: number | undefined
    const secondStarted = latch()
    external.mockImplementation(async (exe, args, config) => {
      refuseSpent(exe, config)
      if (exe === 'aws' && args[1] === 'list-images' && args[args.indexOf('--repository-name') + 1] === 'workers/other') {
        otherStartedAt = Date.now()
      }
      if (exe === 'helper' && args[1] === 'publish' && config.env?.ECR_REPO === 'workers/worker') {
        attempts++
        if (attempts === 1) {
          jest.advanceTimersByTime(firstAttemptMs)
          writeFileSync(config.env.GITHUB_OUTPUT!, 'outcome=absent\n')
          return ''
        }
        secondTimeoutMs = config.timeoutMs
        secondCopySeconds = config.env.COPY_TIMEOUT_SECONDS
        secondStarted.release()
        await hold('helper', config, new Promise(() => undefined))
      }
      return invoke(exe, args, config)
    })
    const stderr = jest.spyOn(process.stderr, 'write').mockImplementation(() => true)
    controlTime()
    try {
      const deadline = Date.now() + options.budgets.channelMs
      const run = publishChannels(options)
      await Promise.race([secondStarted.done, run])
      expect(secondCopySeconds).toBe('120')
      expect(secondTimeoutMs).toBe(options.budgets.channelMs - firstAttemptMs)
      await jest.advanceTimersByTimeAsync(deadline - Date.now())
      const results = await run
      expect(attempts).toBe(2)
      expect(otherStartedAt).toBe(deadline)
      expect(results).toContainEqual({
        channel: 'posthog-cloud/worker', decision: 'blocked',
        reason: 'posthog-cloud/worker: Error: posthog-cloud/worker: channel deadline reached'
      })
      expect(results).toContainEqual(expect.objectContaining({channel: 'posthog-cloud/other', decision: 'published'}))
      expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
    } finally { stderr.mockRestore() }
  })

  test('bootstrap seed retries once in-run on absent with full copy limit and writes receipt on second attempt', async () => {
    tags.get('workers/worker')!.clear()
    put('unrelated.txt', 'later build'); commit(); build()
    Object.assign(options.budgets, {copySeconds: 120, readbackSeconds: 30, channelMs: 360000, totalMs: 1560000})
    options.bootstrap = {channel: 'posthog-cloud/worker', revision: base, digest: image(base)}
    const copyTimeouts: string[] = []
    external.mockImplementation(async (exe, args, config) => {
      if (exe === 'helper' && args[1] === 'publish' && config.env?.ECR_REPO === 'workers/worker') {
        copyTimeouts.push(config.env.COPY_TIMEOUT_SECONDS ?? '')
        if (copyTimeouts.length === 1) {
          writeFileSync(config.env.GITHUB_OUTPUT!, 'outcome=absent\n')
          return ''
        }
      }
      return invoke(exe, args, config)
    })
    const results = await publishChannels(options)
    expect(copyTimeouts).toEqual(['60', '120'])
    expect(results).toContainEqual(expect.objectContaining({
      channel: 'posthog-cloud/worker', decision: 'published', outcome: 'present-at-expected-digest', tag: alias(base), digest: image(base)
    }))
    expect(tags.get('workers/worker')!.get(alias(base))).toBe(image(base))
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(true)
  })

  test.each(['rejected', 'timed out', 'missing outcome', 'invalid outcome', 'reported unknown', 'reported absent', 'reported integrity-mismatch'])('helper failure preserves its outcome and reason: %s', async mode => {
    put('worker/run.py', 'relevant'); commit(); build()
    external.mockImplementation(async (executable, args, config) => {
      if (executable === 'helper' && args[1] === 'publish' && config.env?.ECR_REPO === 'workers/worker') {
        if (mode === 'rejected') throw new Error('copy helper crashed')
        if (mode === 'timed out') return jest.requireActual<typeof import('../src/shared-image-command')>('../src/shared-image-command').command('helper', [
          '-c', 'printf "fixture primary diagnostic\\n" >&2; sleep 30'
        ], {...config, timeoutMs: 200})
        if (mode.startsWith('reported ')) return jest.requireActual<typeof import('../src/shared-image-command')>('../src/shared-image-command').command('helper', [
          '-c', 'printf "outcome=%s\\n" "$1" >> "$GITHUB_OUTPUT"; printf "fixture primary diagnostic\\n" >&2', 'fixture', mode.slice(9)
        ], config)
        if (mode === 'invalid outcome') writeFileSync(config.env.GITHUB_OUTPUT!, 'outcome=invalid\n')
        return ''
      }
      return invoke(executable, args, config)
    })
    const diagnostic = jest.spyOn(process.stderr, 'write').mockImplementation(() => true)
    try {
      const result = (await publishChannels(options)).find(row => row.channel.endsWith('/worker'))
      expect(result).toMatchObject({decision: 'blocked', outcome: mode.startsWith('reported ') ? mode.slice(9) : 'unknown', reason: expect.stringContaining(mode.startsWith('reported ') || mode === 'timed out' ? 'fixture primary diagnostic' : mode === 'rejected' ? 'copy helper crashed' : 'no recognized outcome')})
      if (mode.startsWith('reported ')) expect(diagnostic).toHaveBeenCalledWith('fixture primary diagnostic\n')
      if (mode === 'timed out') {
        expect(diagnostic).toHaveBeenCalledWith('fixture primary diagnostic')
        expect(result?.reason).toContain('helper: timed out')
      }
      expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
      expect(JSON.parse(readFileSync(path.join(options.evidence, 'results.json'), 'utf8'))).toContainEqual(result)
    } finally { diagnostic.mockRestore() }
  })

  test.each(['seed', 'interrupted copy retry', 'stray tag', 'retry after advancement', 'retry without source', 'unavailable seed', 'missing seed', 'conflict', 'missing historical policy', 'missing fingerprint', 'wrong fingerprint', 'newer seed', 'seed digest from another revision', 'present seed from another revision', 'present seed with historical destination changed'])('bootstrap: %s', async mode => {
    const entries = tags.get('workers/worker')!
    entries.clear()
    if (mode === 'seed') tags.get('workers/other')!.clear()
    if (['missing historical policy', 'missing fingerprint', 'wrong fingerprint'].includes(mode)) {
      git('checkout', '--orphan', 'old')
      git('rm', '-rf', '.'); put('old.txt', 'old'); base = commit()
      put(POLICY_PATH, policy(['worker/**'], mode === 'missing historical policy' ? {bootstrapPolicyDigest: policyDigest(['worker/**'])} : mode === 'wrong fingerprint' ? {bootstrapPolicyDigest: 'f'.repeat(64)} : {})); commit()
    }
    if (mode === 'present seed with historical destination changed') {
      const previous = loadPolicy(policy())
      previous.images['posthog-cloud'].channels.worker.repository = 'workers/previous'
      put(POLICY_PATH, yaml.dump(previous)); base = commit()
      put(POLICY_PATH, policy())
    }
    put('unrelated.txt', 'later build'); commit(); build()
    options.bootstrap = {channel: 'posthog-cloud/worker', revision: base, digest: image(base)}
    if (mode === 'retry after advancement' || mode === 'retry without source') { entries.set(alias(base), image(base)); entries.set(options.alias, options.digest) }
    if (mode === 'retry without source' || mode === 'unavailable seed') external.mockImplementation(async (exe, args, config) => {
      if (mode === 'retry without source' && exe === 'client' && args[2].includes('/posthog-cloud@')) throw new Error('source expired')
      if (mode === 'unavailable seed' && exe === 'helper' && args[1] === 'read') throw new Error('seed read failed')
      return invoke(exe, args, config)
    })
    if (mode === 'unavailable seed') entries.set(options.alias, options.digest)
    if (mode === 'missing seed') { untagged.get('workers/worker')!.add(image(base)); entries.set(options.alias, options.digest) }
    if (mode === 'stray tag') entries.set('latest', image(base))
    if (mode === 'conflict') entries.set(alias(base), image(base, 'https://example.invalid/conflict'))
    if (mode === 'seed digest from another revision' || mode === 'present seed from another revision') (options.bootstrap as Bootstrap).digest = image(options.revision)
    if (mode.startsWith('present seed')) entries.set(alias(base), (options.bootstrap as Bootstrap).digest)
    if (mode === 'newer seed') {
      put('future.txt', 'future seed'); const future = commit()
      options.bootstrap = {channel: 'posthog-cloud/worker', revision: future, digest: image(future)}
      git('checkout', '--detach', options.revision)
    }
    if (mode === 'interrupted copy retry') {
      const children = untagged.get('workers/worker')!
      const child = image(base, `https://github.com/${CANONICAL_SOURCE_REPOSITORY}`, 'child manifest')
      external.mockImplementation(async (exe, args, config) => {
        if (exe === 'helper' && args[1] === 'publish' && !children.size) {
          children.add(child)
          throw new Error('copy interrupted after child upload')
        }
        return invoke(exe, args, config)
      })
      expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))).toMatchObject({
        decision: 'blocked', outcome: 'unknown', reason: expect.stringContaining('copy interrupted after child upload')
      })
      expect(entries.size).toBe(0)
      expect(children).toEqual(new Set([child]))
      expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(false)
    }
    if (mode === 'seed') external.mockClear()
    const result = (await publishChannels(options)).find(row => row.channel.endsWith('/worker'))!
    const succeeds = ['seed', 'interrupted copy retry', 'stray tag', 'retry after advancement', 'retry without source', 'missing historical policy'].includes(mode)
    expect(result.decision).toBe(succeeds ? mode.startsWith('retry') ? 'present' : 'published' : 'blocked')
    if (mode === 'interrupted copy retry' || mode === 'stray tag') {
      expect(result).toMatchObject({outcome: 'present-at-expected-digest', tag: alias(base), digest: image(base)})
      expect(entries.get(alias(base))).toBe(image(base))
    }
    if (mode === 'stray tag') expect(entries.get('latest')).toBe(image(base))
    if (['conflict', 'missing seed', 'unavailable seed'].includes(mode)) expect(result.reason).toContain(mode === 'conflict' ? 'seed digest conflict' : mode === 'missing seed' ? 'seed missing in nonempty destination' : 'seed readback unavailable: Error: seed read failed')
    if (mode === 'newer seed') expect(result.reason).toContain('seed is newer than the executing revision')
    if (mode === 'wrong fingerprint') expect(result.reason).toContain('must match the reviewed current policy')
    if (mode.startsWith('present seed')) {
      expect(result.reason).toContain(mode === 'present seed from another revision' ? 'Image revision differs' : 'historical destination changed')
      expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(false)
    }
    if (mode === 'seed digest from another revision') {
      expect(result.reason).toContain('Image revision differs')
      expect(entries.size).toBe(0)
    }
    if (mode === 'seed') {
      expect(tags.get('workers/other')!.size).toBe(0)
      expectSourceVerifiedBeforePublish(image(base), 'workers/worker')
    }
    if (succeeds) expect(JSON.parse(readFileSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'), 'utf8'))).toEqual({
      version: 1, sourceRepository: CANONICAL_SOURCE_REPOSITORY, sourceImage: `${options.registry}/${options.repository}`,
      destination: {registry: options.registry, repository: 'workers/worker'}, policyRevision: options.revision,
      policyDigest: policyDigest(['worker/**']), seedRevision: base, ordinal: Number(alias(base).slice(1, 13)),
      tag: alias(base), digest: image(base), outcome: 'present-at-expected-digest'
    })
  })

  test.each(['manifest', 'channel'])('exact seed retry after filter change when seed predates %s', async gap => {
    const entries = tags.get('workers/worker')!
    entries.clear()
    if (gap === 'manifest') git('rm', POLICY_PATH)
    else {
      const previous = loadPolicy(policy())
      delete previous.images['posthog-cloud'].channels.worker
      put(POLICY_PATH, yaml.dump(previous))
    }
    const seedRevision = commit()
    const seedDigest = image(seedRevision)
    const adoption = {bootstrapPolicyDigest: policyDigest(['worker/**'])}
    put(POLICY_PATH, policy(['worker/**'], adoption)); commit(); build()
    const request = {channel: 'posthog-cloud/worker', revision: seedRevision, digest: seedDigest}
    options.bootstrap = request
    expect((await publishChannels(options)).find(row => row.channel === request.channel)?.decision).toBe('published')
    const receipt = path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json')
    rmSync(receipt)
    put(POLICY_PATH, policy(['worker/**', 'dependency/**'], adoption)); commit(); build()
    options.bootstrap = undefined
    expect((await publishChannels(options)).find(row => row.channel === request.channel)?.decision).toBe('published')
    expect(entries.get(options.alias)).toBe(options.digest)
    expect(entries.get(alias(seedRevision))).toBe(seedDigest)
    external.mockClear()
    options.bootstrap = request
    const result = (await publishChannels(options)).find(row => row.channel === request.channel)!
    expect(result).toMatchObject({decision: 'present', outcome: 'present-at-expected-digest', tag: alias(seedRevision), digest: seedDigest})
    expect(JSON.parse(readFileSync(receipt, 'utf8'))).toEqual({
      version: 1, sourceRepository: CANONICAL_SOURCE_REPOSITORY, sourceImage: `${options.registry}/${options.repository}`,
      destination: {registry: options.registry, repository: 'workers/worker'}, policyRevision: options.revision,
      policyDigest: policyDigest(['worker/**', 'dependency/**']), seedRevision, ordinal: Number(alias(seedRevision).slice(1, 13)),
      tag: alias(seedRevision), digest: seedDigest, outcome: 'present-at-expected-digest'
    })
    expect(external.mock.calls.filter(([executable, args]) => executable === 'helper' && args[1] === 'publish')).toHaveLength(0)
  })

  test('manual seed recovers a missing receipt after an automatic first publication receipt write fails', async () => {
    const entries = tags.get('workers/worker')!
    entries.clear()
    put('unrelated.txt', 'auto-seed build')
    const seededRevision = commit()
    build()
    const seededTag = options.alias
    const seededDigest = options.digest
    const receipt = path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json')
    mkdirSync(receipt, {recursive: true})

    const failedResults = await publishChannels(options)
    expect(failedResults.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
      decision: 'blocked', reason: expect.stringMatching(/^posthog-cloud\/worker: Error: EISDIR/)
    })
    expect(entries.get(seededTag)).toBe(seededDigest)

    rmSync(receipt, {recursive: true, force: true})
    const rerunResults = await publishChannels(options)
    expect(rerunResults.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
      decision: 'present', outcome: 'present-at-expected-digest', tag: seededTag, digest: seededDigest
    })
    expect(existsSync(receipt)).toBe(false)

    put('unrelated2.txt', 'later build')
    commit()
    build()
    external.mockClear()
    options.bootstrap = {channel: 'posthog-cloud/worker', revision: seededRevision, digest: seededDigest}
    const recovered = (await publishChannels(options)).find(row => row.channel === 'posthog-cloud/worker')!
    expect(recovered).toMatchObject({
      decision: 'present', outcome: 'present-at-expected-digest', tag: seededTag, digest: seededDigest
    })
    expect(JSON.parse(readFileSync(receipt, 'utf8'))).toEqual({
      version: 1, sourceRepository: CANONICAL_SOURCE_REPOSITORY, sourceImage: `${options.registry}/${options.repository}`,
      destination: {registry: options.registry, repository: 'workers/worker'}, policyRevision: options.revision,
      policyDigest: policyDigest(['worker/**']), seedRevision: seededRevision, ordinal: Number(seededTag.slice(1, 13)),
      tag: seededTag, digest: seededDigest, outcome: 'present-at-expected-digest'
    })
    expect(external.mock.calls.filter(([executable, args]) => executable === 'helper' && args[1] === 'publish')).toHaveLength(0)
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test.each(['manifest', 'channel', 'missing fingerprint'])('seed predating %s uses the immutable fingerprint until adoption', async mode => {
    const predatesManifest = mode === 'manifest'
    if (predatesManifest) git('rm', POLICY_PATH)
    else {
      const previous = loadPolicy(policy())
      delete previous.images['posthog-cloud'].channels.worker
      put(POLICY_PATH, yaml.dump(previous))
    }
    const seedRevision = commit(); seed(seedRevision)
    put(POLICY_PATH, policy(['worker/**'], mode === 'missing fingerprint' ? {} : {bootstrapPolicyDigest: policyDigest(['worker/**'])})); commit(); build()
    if (mode === 'missing fingerprint') {
      expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))).toMatchObject({decision: 'blocked', reason: expect.stringContaining('missing bootstrapPolicyDigest for historical policy gap')})
      return
    }
    expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))?.decision).toBe('unchanged')
    put('worker/run.py', 'relevant'); commit(); build()
    expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))?.decision).toBe('published')
    put(POLICY_PATH, policy(['worker/**', 'dependency/**'], {bootstrapPolicyDigest: policyDigest(['worker/**'])})); commit(); build()
    expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))?.decision).toBe('published')
    put(POLICY_PATH, policy(['worker/**', 'dependency/**'], {bootstrapPolicyDigest: 'f'.repeat(64)})); commit(); build()
    expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))).toMatchObject({decision: 'blocked', reason: expect.stringContaining('cannot change')})
  })

  const requested = (name: string): Bootstrap => ({channel: `posthog-cloud/${name}`, revision: 'a'.repeat(40), digest: `sha256:${'a'.repeat(64)}`})
  test.each([
    ['force scalar', '*', undefined],
    ['force unknown', ['posthog-cloud/missing'], undefined],
    ['force non-string', [7], undefined],
    ['null seed', [], null],
    ['primitive seed', [], 7],
    ['extra seed key', [], {channel: 'posthog-cloud/worker', revision: 'a'.repeat(40), digest: `sha256:${'a'.repeat(64)}`, extra: true}],
    ['unknown seed channel', [], {channel: 'posthog-cloud/missing', revision: 'a'.repeat(40), digest: `sha256:${'a'.repeat(64)}`}],
    ['short seed revision', [], {channel: 'posthog-cloud/worker', revision: 'a', digest: `sha256:${'a'.repeat(64)}`}],
    ['invalid seed digest', [], {channel: 'posthog-cloud/worker', revision: 'a'.repeat(40), digest: 'invalid'}],
    ['seed with force', ['posthog-cloud/worker'], {channel: 'posthog-cloud/worker', revision: 'a'.repeat(40), digest: `sha256:${'a'.repeat(64)}`}, 'Bootstrap requires an empty force list'],
    ['a list with no seeds', [], [], 'Bootstrap requires at least one seed'],
    ['a list with a repeated channel', [], [requested('worker'), requested('other'), requested('worker')], 'Bootstrap requires each channel once: seed 2 repeats posthog-cloud/worker'],
    ['a list with a seed with an extra key', [], [requested('worker'), {...requested('other'), extra: true}], 'digest in seed 1 (posthog-cloud/other)'],
    ['a list with a digest inside an array', [], [requested('worker'), {...requested('other'), digest: [requested('other').digest]}], 'digest in seed 1 (posthog-cloud/other)'],
    ['a list with a revision inside an array', [], [requested('worker'), {...requested('other'), revision: [requested('other').revision]}], 'digest in seed 1 (posthog-cloud/other)'],
    ['a list with force for another channel', ['posthog-cloud/other'], [requested('worker')], 'Bootstrap requires an empty force list'],
    ['a list with a revision object that cannot become a string', [], [requested('worker'), {...requested('other'), revision: {toString: 7}}], 'digest in seed 1 (posthog-cloud/other)']
  ])('request validation rejects %s', (_name, force, bootstrap, message = String(_name).startsWith('force') ? 'Force requires' : 'Bootstrap requires') => {
    const loaded = loadPolicy(policy())
    expect(() => validateRequests(loaded, force, bootstrap, channelKeys(loaded))).toThrow(message)
  })

  test('bootstrap seeds every listed channel and blocks only the seed that fails', async () => {
    const names = ['worker', 'other', 'third']
    channelPolicy(names); base = commit()
    put('unrelated.txt', 'later build'); commit(); build()
    for (const name of names) tags.set(`workers/${name}`, new Map())
    const conflict = image(base, 'https://example.invalid/conflict')
    tags.get('workers/other')!.set(alias(base), conflict)
    options.bootstrap = names.map(name => ({channel: `posthog-cloud/${name}`, revision: base, digest: image(base)}))
    const results = await publishChannels(options)
    expect(results).toHaveLength(3)
    expect(results).toContainEqual({channel: 'posthog-cloud/other', decision: 'blocked', reason: expect.stringContaining('posthog-cloud/other: seed digest conflict')})
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/other.json'))).toBe(false)
    expect([...tags.get('workers/other')!]).toEqual([[alias(base), conflict]])
    for (const name of ['worker', 'third']) {
      expect(results).toContainEqual(expect.objectContaining({channel: `posthog-cloud/${name}`, decision: 'published', tag: alias(base), digest: image(base)}))
      expect(tags.get(`workers/${name}`)!.get(alias(base))).toBe(image(base))
      expect(JSON.parse(readFileSync(path.join(options.evidence, `bootstrap/posthog-cloud/${name}.json`), 'utf8'))).toMatchObject({
        destination: {registry: options.registry, repository: `workers/${name}`}, seedRevision: base, tag: alias(base), digest: image(base), outcome: 'present-at-expected-digest'
      })
    }
  })

  test.each([
    ['a manual', 'is cut off at its deadline', false],
    ['a manual', 'finishes just after its deadline', true],
    ['an automatic', 'is cut off at its deadline', false],
    ['an automatic', 'finishes just after its deadline', true]
  ])('%s seed whose copy %s is blocked at that deadline and gets no receipt', async (seedKind, _mode, finishes) => {
    for (const entries of tags.values()) entries.clear()
    put('unrelated.txt', 'later build'); commit(); build()
    const isManual = seedKind === 'a manual'
    if (isManual) {
      options.bootstrap = ['worker', 'other'].map(name => ({channel: `posthog-cloud/${name}`, revision: base, digest: image(base)}))
    }
    const expectedTag = isManual ? alias(base) : options.alias
    Object.assign(options.budgets, {concurrency: 1, channelMs: 10000})
    const copy = latch()
    let copyStartedAt: number | undefined
    const copyStarted = latch()
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'helper' && args[1] === 'publish' && configuration.env?.ECR_REPO === 'workers/worker') {
        copyStartedAt = Date.now(); copyStarted.release()
        if (finishes) setTimeout(copy.release, deadline - Date.now())
        await hold('helper', configuration, copy.done)
      }
      return invoke(executable, args, configuration)
    })
    controlTime()
    const deadline = Date.now() + options.budgets.channelMs
    const run = publishChannels(options)
    await Promise.race([copyStarted.done, run])
    expect(copyStartedAt).toBeLessThan(deadline)
    await jest.advanceTimersByTimeAsync(deadline - Date.now())
    copy.release()
    const results = await run
    expect(results).toContainEqual({channel: 'posthog-cloud/worker', decision: 'blocked', reason: 'posthog-cloud/worker: Error: posthog-cloud/worker: channel deadline reached'})
    expect(results).toContainEqual(expect.objectContaining({channel: 'posthog-cloud/other', decision: 'published', tag: expectedTag}))
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/other.json'))).toBe(true)
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(false)
    expect(tags.get('workers/worker')!.has(expectedTag)).toBe(finishes)
  })

  test('a receipt that cannot be written blocks its channel and the next seed still runs', async () => {
    for (const entries of tags.values()) entries.clear()
    put('unrelated.txt', 'later build'); commit(); build()
    options.bootstrap = ['worker', 'other'].map(name => ({channel: `posthog-cloud/${name}`, revision: base, digest: image(base)}))
    options.budgets.concurrency = 1
    mkdirSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'), {recursive: true})
    const results = await publishChannels(options)
    expect(results).toEqual([
      {channel: 'posthog-cloud/worker', decision: 'blocked', reason: expect.stringMatching(/^posthog-cloud\/worker: Error: EISDIR/)},
      expect.objectContaining({channel: 'posthog-cloud/other', decision: 'published', tag: alias(base)})
    ])
    expect(JSON.parse(readFileSync(path.join(options.evidence, 'results.json'), 'utf8'))).toEqual(results)
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/other.json'))).toBe(true)
  })

  test('a bootstrap list with a repeated channel is refused before any registry call', async () => {
    put('unrelated.txt', 'later build'); commit(); build()
    options.bootstrap = ['worker', 'other', 'worker'].map(name => ({channel: `posthog-cloud/${name}`, revision: base, digest: image(base)}))
    await expect(publishChannels(options)).rejects.toThrow('Bootstrap requires each channel once: seed 2 repeats posthog-cloud/worker')
    expect(external.mock.calls.filter(([executable]) => executable !== 'git')).toEqual([])
  })

  test('omitted retry delays wait five and fifteen seconds before the third policy blob fetch publishes', async () => {
    put('worker/run.py', 'changed'); commit(); build()
    delete options.budgets.retryDelaysMs
    const policyBlob = git('rev-parse', `${options.revision}:${POLICY_PATH}`)
    const fetchAttempts: number[] = []
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'git') {
        if (args[0] === 'cat-file' && args[1] === '-e' && args[2] === policyBlob && fetchAttempts.length < 3) {
          throw new Error('policy blob is missing')
        }
        if (args[0] === 'fetch') {
          fetchAttempts.push(Date.now())
          if (fetchAttempts.length < 3) throw new Error('transient policy blob fetch failure')
          return ''
        }
        return execFileSync('git', args, {
          cwd: repo, env: {...process.env, ...configuration.env}, input: configuration.input, encoding: 'utf8'
        })
      }
      return invoke(executable, args, configuration)
    })
    jest.useFakeTimers()
    try {
      const result = publishChannels(options).catch((error: unknown) => error)
      await jest.runAllTimersAsync()
      expect(fetchAttempts.slice(1).map((time, index) => time - fetchAttempts[index])).toEqual([5000, 15000])
      expect(await result).toContainEqual(expect.objectContaining({
        channel: 'posthog-cloud/worker', decision: 'published', outcome: 'present-at-expected-digest'
      }))
      expect(tags.get('workers/worker')!.get(options.alias)).toBe(options.digest)
    } finally {
      jest.useRealTimers()
    }
  })

  test.each([
    ...[0, -1, 1.5, Infinity].map(value => ['registryMs', value] as const),
    ...[null, 0, '5 15', [], [0], [0, 0, 0], [-1, 0], [0, 1.5], [0, Infinity], [0, Number.MAX_SAFE_INTEGER + 1], [0, '15']]
      .map(value => ['retryDelaysMs', value] as const)
  ])('invalid budget %s=%j rejects before commands', async (name, value) => {
    build(); Object.assign(options.budgets, {[name]: value})
    await expect(publishChannels(options)).rejects.toThrow(`Invalid publisher budget: ${name}`)
    expect(external).not.toHaveBeenCalled()
  })

  test.each(['missing imageIds', 'numeric tag', 'numeric token', 'empty token', 'repeated token', 'read unknown', 'read absent', 'read malformed digest', 'invalid digest', 'missing annotations'])('registry responses reject %s', async mode => {
    put('worker/run.py', mode); commit(); build()
    let pages = 0
    external.mockImplementation(async (exe, args, config) => {
      if (exe === 'aws' && args[1] === 'list-images') {
        if (++pages > 6) throw new Error('fixture pagination limit reached')
        if (mode === 'missing imageIds') return '{}'
        if (mode === 'numeric tag') return JSON.stringify({imageIds: [{imageTag: 7}]})
        if (mode.endsWith('token') && (mode !== 'numeric token' || !args.includes('--next-token'))) return JSON.stringify({imageIds: [], nextToken: mode === 'numeric token' ? 7 : mode === 'empty token' ? '' : 'repeat'})
      }
      if (exe === 'helper' && args[1] === 'read') {
        if (mode === 'read unknown') throw new Error('frontier read failed')
        if (mode === 'read absent') { writeFileSync(config.env!.GITHUB_OUTPUT!, 'outcome=absent\n'); return 'None' }
        if (mode === 'read malformed digest') { writeFileSync(config.env!.GITHUB_OUTPUT!, 'outcome=integrity-mismatch\n'); return 'invalid' }
      }
      return invoke(exe, args, config)
    })
    if (mode === 'invalid digest') tags.get('workers/worker')!.set(alias(base), 'invalid')
    if (mode === 'missing annotations') {
      const raw = JSON.stringify({schemaVersion: 2})
      const digest = `sha256:${createHash('sha256').update(raw).digest('hex')}`
      manifests.set(digest, raw); tags.get('workers/worker')!.set(alias(base), digest)
    }
    const reasons: Record<string, string> = {
      'missing imageIds': 'invalid frontier page', 'numeric tag': 'Invalid frontier tag',
      'numeric token': 'invalid or repeated pagination token', 'empty token': 'invalid or repeated pagination token', 'repeated token': 'invalid or repeated pagination token',
      'read unknown': 'frontier readback unavailable', 'read absent': 'frontier disappeared during readback',
      'read malformed digest': 'frontier disappeared during readback', 'invalid digest': 'frontier disappeared during readback', 'missing annotations': 'invalid canonical source/revision metadata'
    }
    expect((await publishChannels(options)).find(row => row.channel.endsWith('/worker'))).toMatchObject({decision: 'blocked', reason: expect.stringContaining(reasons[mode])})
    expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
  })

  test('helper publication logs are forwarded while readback digests remain protocol data', async () => {
    const registry = new ReleaseRegistry(repo, options.regctl, options.helper, options.budgets, Infinity)
    const source = {repository: options.repository, registry: options.registry}
    const destination = {registry: options.registry, repository: 'workers/worker'}
    const output = jest.spyOn(process.stdout, 'write').mockImplementation(() => true)
    try {
      expect(await registry.read(destination, alias(base), image(base))).toEqual({outcome: 'present-at-expected-digest', digest: image(base)})
      expect(output).not.toHaveBeenCalled()
      external.mockImplementation(async (exe, args, config) => {
        const result = await invoke(exe, args, config)
        return exe === 'helper' && args[1] === 'publish' ? 'publication notice\n' : result
      })
      expect(await registry.publish(source, destination, image(base), alias(base))).toEqual({outcome: 'present-at-expected-digest'})
      expect(output).toHaveBeenCalledWith('publication notice\n')
    } finally { output.mockRestore() }
  })

  test('registry identity rejects an invalid digest before requesting manifest bytes', async () => {
    const registry = new ReleaseRegistry(repo, options.regctl, options.helper, options.budgets, Infinity)
    await expect(registry.identity('registry.example.com', 'posthog-cloud', 'invalid')).rejects.toThrow('Expected exact image digest')
    expect(external).not.toHaveBeenCalled()
  })

  test.each(['short revision', 'ordinal zero', 'ordinal too long', 'missing policy', 'symlink policy'])('history API rejects %s', async mode => {
    build()
    if (mode === 'symlink policy') { git('rm', POLICY_PATH); git('update-index', '--add', '--cacheinfo', `120000,${git('hash-object', '-w', '--stdin')},${POLICY_PATH}`); git('commit', '-m', 'symlink') }
    if (mode === 'missing policy') { git('rm', POLICY_PATH); commit() }
    const history = new SourceHistory(repo, {...options.budgets, retryDelaysMs: [0, 0]})
    if (mode.startsWith('ordinal')) external.mockImplementation(async (exe, args, config) => args.includes('--count') ? mode === 'ordinal zero' ? '0' : '1000000000000' : invoke(exe, args, config))
    const result = mode === 'missing policy' || mode === 'symlink policy' ? history.current(git('rev-parse', 'HEAD')) : history.alias(mode === 'short revision' ? 'abcdef' : options.revision)
    await expect(result).rejects.toThrow(mode === 'short revision' ? 'Expected full source revision' : mode.startsWith('ordinal') ? 'Source ordinal is out of range' : mode === 'missing policy' ? 'policy is missing' : 'expected a regular policy file')
  })

  test.each([
    false,
    true
  ])('bounds worker concurrency across 41 configured channels (transient absent retry=%s)', async retryOnce => {
    const channelCount = 41
    const configured = loadPolicy(policy())
    const channels = Object.fromEntries(Array.from({length: channelCount}, (_, index) => {
      const name = `worker-${index + 1}`
      return [name, {repository: `workers/${name}`, filter: 'worker'}]
    }))
    configured.images['posthog-cloud'].channels = channels
    put(POLICY_PATH, yaml.dump(configured))
    const frontier = commit()
    const frontierTag = alias(frontier)
    const frontierDigest = image(frontier)
    for (const {repository} of Object.values(channels)) {
      tags.set(repository, new Map([[frontierTag, frontierDigest]]))
    }
    put('worker/run.py', 'changed')
    commit()
    build()
    options.budgets.concurrency = 8

    let inProgress = 0
    let peak = 0
    let targetAttempts = 0
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'aws' && args[1] === 'list-images') {
        inProgress++
        peak = Math.max(peak, inProgress)
      }
      if (retryOnce && executable === 'helper' && args[1] === 'publish' && configuration.env?.ECR_REPO === 'workers/worker-16') {
        targetAttempts++
        if (targetAttempts === 1) {
          await new Promise(resolve => setImmediate(resolve))
          writeFileSync(configuration.env.GITHUB_OUTPUT ?? '', 'outcome=absent\n')
          return ''
        }
      }
      const response = await invoke(executable, args, configuration)
      if (executable === 'helper' && args[1] === 'publish') inProgress--
      return response
    })
    const results = await publishChannels(options)
    expect(results).toHaveLength(channelCount)
    const resultsByChannel = new Map(results.map(result => [result.channel, result]))
    for (const [name, {repository}] of Object.entries(channels)) {
      expect(tags.get(repository)?.get(options.alias)).toBe(options.digest)
      expect(resultsByChannel.get(`posthog-cloud/${name}`)).toMatchObject({
        decision: 'published', tag: options.alias, digest: options.digest, outcome: 'present-at-expected-digest'
      })
    }
    if (retryOnce) expect(targetAttempts).toBe(2)
    expect(inProgress).toBe(0)
    expect(peak).toBe(8)
  })

  test('a channel waiting on its own history frees its slot at its deadline and copies nothing afterwards', async () => {
    const names = Array.from({length: 9}, (_, index) => `worker-${index + 1}`)
    channelPolicy(names); const frontier = commit()
    put('worker/run.py', 'slow frontier'); const slowFrontier = commit()
    for (const name of names) {
      const revision = name === 'worker-1' ? slowFrontier : frontier
      tags.set(`workers/${name}`, new Map([[alias(revision), image(revision)]]))
    }
    put('worker/run.py', 'changed'); commit(); build()
    Object.assign(options.budgets, {concurrency: 8, channelMs: 10000})
    const laterStartMs = 1000
    const slowHistory = latch()
    const sharedHistory = latch()
    const slowHistoryStarted = latch()
    let slowRead: Promise<string> | undefined
    let ninthListedAt: number | undefined
    external.mockImplementation(async (executable, args, configuration) => {
      const repository = args[args.indexOf('--repository-name') + 1]
      if (executable === 'aws' && args[1] === 'list-images' && repository === 'workers/worker-1') jest.advanceTimersByTime(laterStartMs)
      if (executable === 'aws' && args[1] === 'list-images' && repository === 'workers/worker-9') ninthListedAt = Date.now()
      if (executable === 'git' && args.includes('--name-status')) {
        if (args.includes(`${slowFrontier}..${options.revision}`)) {
          slowHistoryStarted.release()
          slowRead = hold('git', configuration, slowHistory.done).then(() => invoke(executable, args, configuration))
          return slowRead
        }
        await hold('git', configuration, sharedHistory.done)
      }
      return invoke(executable, args, configuration)
    })
    controlTime()
    const slowDeadline = Date.now() + options.budgets.channelMs
    const run = publishChannels(options)
    await Promise.race([slowHistoryStarted.done, run])
    expect(ninthListedAt).toBeUndefined()
    await jest.advanceTimersByTimeAsync(slowDeadline - Date.now())
    await new Promise(resolve => setImmediate(resolve))
    expect(ninthListedAt).toBe(slowDeadline)
    sharedHistory.release()
    slowHistory.release()
    const results = await run
    expect(results).toContainEqual({channel: 'posthog-cloud/worker-1', decision: 'blocked', reason: 'posthog-cloud/worker-1: Error: posthog-cloud/worker-1: channel deadline reached'})
    for (const name of names.slice(1)) {
      expect(results).toContainEqual(expect.objectContaining({channel: `posthog-cloud/${name}`, decision: 'published', tag: options.alias}))
      expect(tags.get(`workers/${name}`)!.get(options.alias)).toBe(options.digest)
    }
    expect(await slowRead).toContain('worker/run.py')
    await new Promise(resolve => setImmediate(resolve))
    expect(external.mock.calls.filter(([executable, args, configuration]) => executable === 'helper' && args[1] === 'publish' && configuration.env?.ECR_REPO === 'workers/worker-1' && configuration.timeoutMs > 0)).toEqual([])
    expect(tags.get('workers/worker-1')!.has(options.alias)).toBe(false)
  })

  test('a shared comparison outlasting one channel still serves the channel with more time left', async () => {
    channelPolicy(['early', 'present', 'late']); const frontier = commit()
    put('worker/run.py', 'changed'); commit(); build()
    for (const name of ['early', 'late']) tags.set(`workers/${name}`, new Map([[alias(frontier), image(frontier)]]))
    tags.set('workers/present', new Map([[options.alias, options.digest]]))
    options.budgets.channelMs = 10000
    const comparison = latch()
    const comparisonStarted = latch()
    const present = latch()
    const lateStarted = latch()
    external.mockImplementation(async (executable, args, configuration) => {
      const repository = args[args.indexOf('--repository-name') + 1]
      if (executable === 'aws' && repository === 'workers/present') await hold('aws', configuration, present.done)
      if (executable === 'aws' && repository === 'workers/late') lateStarted.release()
      if (executable === 'git' && args.includes('--name-status')) {
        comparisonStarted.release()
        await hold('git', configuration, comparison.done)
      }
      return invoke(executable, args, configuration)
    })
    controlTime()
    const earlyDeadline = Date.now() + options.budgets.channelMs
    const run = publishChannels(options)
    await Promise.race([comparisonStarted.done, run])
    jest.advanceTimersByTime(options.budgets.channelMs / 2)
    present.release()
    await Promise.race([lateStarted.done, run])
    await jest.advanceTimersByTimeAsync(earlyDeadline - Date.now())
    comparison.release()
    const results = await run
    expect(results).toContainEqual({channel: 'posthog-cloud/early', decision: 'blocked', reason: 'posthog-cloud/early: Error: posthog-cloud/early: channel deadline reached'})
    expect(results).toContainEqual(expect.objectContaining({channel: 'posthog-cloud/late', decision: 'published', tag: options.alias}))
    expect(tags.get('workers/late')!.get(options.alias)).toBe(options.digest)
    expect(tags.get('workers/early')!.has(options.alias)).toBe(false)
    expect(external.mock.calls.filter(([executable, args]) => executable === 'git' && args.includes('--name-status') && args.includes(`${frontier}..${options.revision}`))).toHaveLength(1)
  })

  test.each([
    ['equals', 10000],
    ['comes before', 6000]
  ])('an action total that %s the allowance blocks the running channel and the channel after it by name', async (_mode, totalMs) => {
    put('worker/run.py', 'changed'); put('other/file.py', 'changed'); commit(); build()
    Object.assign(options.budgets, {concurrency: 1, channelMs: 10000, totalMs})
    const comparisonStarted = latch()
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'git' && args.includes('--name-status')) {
        comparisonStarted.release()
        await hold('git', configuration, new Promise(() => undefined))
      }
      return invoke(executable, args, configuration)
    })
    controlTime()
    const actionDeadline = Date.now() + totalMs
    const run = publishChannels(options)
    await Promise.race([comparisonStarted.done, run])
    await jest.advanceTimersByTimeAsync(actionDeadline - Date.now())
    expect(await run).toEqual([
      {channel: 'posthog-cloud/worker', decision: 'blocked', reason: 'posthog-cloud/worker: Error: posthog-cloud/worker: action total reached'},
      {channel: 'posthog-cloud/other', decision: 'blocked', reason: 'posthog-cloud/other: Error: posthog-cloud/other: action total reached'}
    ])
    expect(external.mock.calls.filter(([executable, args]) => executable !== 'git' && args.includes('workers/other'))).toEqual([])
  })

  test.each(['destination', 'alias', 'digest'])('%s errors fail before any channel copy', async mode => {
    put('unrelated.txt', mode); commit(); build()
    if (mode === 'destination') { put(POLICY_PATH, policy(['worker/**'], {repository: 'posthog-cloud'})); commit(); build() }
    if (mode === 'alias') options.alias = `r000000000999-${options.revision.slice(0, 6)}`
    if (mode === 'digest') options.digest = 'invalid'
    await expect(publishChannels(options)).rejects.toThrow(mode === 'destination' ? /worker.*destination conflicts with source/ : mode === 'alias' ? /Built ordered alias differs/ : /successful build digest/)
    if (mode === 'alias' || mode === 'digest') expect(external.mock.calls.every(([executable]) => executable === 'git')).toBe(true)
    expect([...tags.values()].every(entries => !entries.has(options.alias))).toBe(true)
  })

  test('publish evaluates, publishes, and writes results for the build image only across a two-image policy', async () => {
    put(POLICY_PATH, twoImagePolicy())
    const frontier = commit()
    const frontierTag = alias(frontier)
    const frontierDigest = image(frontier)
    for (const repository of ['workers/worker', 'workers/other', 'node-workers/worker', 'node-workers/extra']) {
      tags.set(repository, new Map([[frontierTag, frontierDigest]]))
    }
    put('worker/run.py', 'changed')
    put('node/run.ts', 'changed')
    commit()
    build()

    const touchedRepos = (calls: typeof external.mock.calls): string[] => calls
      .filter(([executable]) => executable !== 'git')
      .flatMap(([executable, args, configuration]) => {
        if (executable === 'aws') return [args[args.indexOf('--repository-name') + 1]]
        if (executable === 'client') return [args[2].slice(args[2].indexOf('/') + 1, args[2].indexOf('@'))]
        if (executable === 'helper') return [configuration.env?.ECR_REPO, configuration.env?.SOURCE_REPO].filter((value): value is string => Boolean(value))
        return []
      })

    external.mockClear()
    const cloudResults = await publishChannels(options)
    expect(cloudResults).toHaveLength(2)
    expect(cloudResults).toEqual(expect.arrayContaining([
      expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'published', tag: options.alias, digest: options.digest}),
      expect.objectContaining({channel: 'posthog-cloud/other', decision: 'unchanged'})
    ]))
    expect(JSON.parse(readFileSync(path.join(options.evidence, 'results.json'), 'utf8'))).toEqual(cloudResults)
    expect(tags.get('workers/worker')!.get(options.alias)).toBe(options.digest)
    expect(tags.get('node-workers/worker')!.has(options.alias)).toBe(false)
    expect(tags.get('node-workers/extra')!.has(options.alias)).toBe(false)
    expect(new Set(touchedRepos(external.mock.calls))).toEqual(new Set(['posthog-cloud', 'workers/worker', 'workers/other']))

    external.mockClear()
    options.repository = 'posthog-node'
    const nodeResults = await publishChannels(options)
    expect(nodeResults).toHaveLength(2)
    expect(nodeResults).toEqual(expect.arrayContaining([
      expect.objectContaining({channel: 'posthog-node/worker', decision: 'published', tag: options.alias, digest: options.digest}),
      expect.objectContaining({channel: 'posthog-node/extra', decision: 'unchanged'})
    ]))
    expect(JSON.parse(readFileSync(path.join(options.evidence, 'results.json'), 'utf8'))).toEqual(nodeResults)
    expect(tags.get('node-workers/worker')!.get(options.alias)).toBe(options.digest)
    expect(external.mock.calls.some(([executable, args, configuration]) =>
      executable === 'helper' && args[1] === 'publish' &&
      configuration.env?.SOURCE_REPO === 'posthog-node' &&
      configuration.env?.ECR_REPO === 'node-workers/worker'
    )).toBe(true)
    expect(new Set(touchedRepos(external.mock.calls))).toEqual(new Set(['posthog-node', 'node-workers/worker', 'node-workers/extra']))
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test('publish does nothing and succeeds when the build image has an empty channel list', async () => {
    const configured = loadPolicy(twoImagePolicy())
    configured.images['posthog-cloud'].channels = {}
    put(POLICY_PATH, yaml.dump(configured))
    commit()
    build()
    external.mockClear()

    const results = await publishChannels(options)
    expect(results).toEqual([])
    expect(JSON.parse(readFileSync(path.join(options.evidence, 'results.json'), 'utf8'))).toEqual([])
    expect(external.mock.calls.filter(([executable]) => executable !== 'git')).toEqual([])

    external.mockClear()
    options.force = ['posthog-node/worker']
    await expect(publishChannels(options)).rejects.toThrow("Force channel posthog-node/worker belongs to another image's build")
    expect(external.mock.calls.filter(([executable]) => executable !== 'git')).toEqual([])

    external.mockClear()
    options.force = []
    options.bootstrap = {channel: 'posthog-node/worker', revision: base, digest: image(base)}
    await expect(publishChannels(options)).rejects.toThrow("Bootstrap seed 0 (posthog-node/worker) belongs to another image's build")
    expect(external.mock.calls.filter(([executable]) => executable !== 'git')).toEqual([])
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test('publish rejects a build repository the policy does not name before any registry call', async () => {
    const configured = loadPolicy(twoImagePolicy())
    delete configured.images['posthog-cloud']
    put(POLICY_PATH, yaml.dump(configured))
    commit()
    build()
    external.mockClear()

    await expect(publishChannels(options)).rejects.toThrow('Unknown source build repository: posthog-cloud')
    expect(external.mock.calls.filter(([executable]) => executable !== 'git')).toEqual([])
  })

  test('force and bootstrap act only on own channels and reject foreign or mixed requests before registry calls', async () => {
    put(POLICY_PATH, twoImagePolicy())
    const frontier = commit()
    const frontierTag = alias(frontier)
    const frontierDigest = image(frontier)
    for (const repository of ['workers/worker', 'workers/other', 'node-workers/worker', 'node-workers/extra']) {
      tags.set(repository, new Map([[frontierTag, frontierDigest]]))
    }
    put('unrelated.txt', 'later build')
    commit()
    build()

    external.mockClear()
    options.force = ['posthog-cloud/worker']
    const forcedResults = await publishChannels(options)
    expect(forcedResults).toEqual(expect.arrayContaining([
      expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'published', tag: options.alias}),
      expect.objectContaining({channel: 'posthog-cloud/other', decision: 'unchanged'})
    ]))
    expect(tags.get('node-workers/worker')!.has(options.alias)).toBe(false)
    expect(external.mock.calls.filter(([executable, args, configuration]) =>
      executable !== 'git' && (args.some(arg => arg.includes('node-workers/')) || configuration.env?.ECR_REPO?.startsWith('node-workers/'))
    )).toEqual([])

    const ownSeed: Bootstrap = {channel: 'posthog-cloud/worker', revision: frontier, digest: frontierDigest}
    const foreignSeed: Bootstrap = {channel: 'posthog-node/worker', revision: frontier, digest: frontierDigest}
    const missingSeed: Bootstrap = {channel: 'posthog-node/missing', revision: frontier, digest: frontierDigest}
    const cases: [string[], Bootstrap | Bootstrap[] | undefined, string][] = [
      [['posthog-node/worker'], undefined, "Force channel posthog-node/worker belongs to another image's build"],
      [['posthog-cloud/worker', 'posthog-node/worker'], undefined, "Force channel posthog-node/worker belongs to another image's build"],
      [['posthog-node/missing'], undefined, 'Force requires explicit configured channel keys'],
      [[], foreignSeed, "Bootstrap seed 0 (posthog-node/worker) belongs to another image's build"],
      [[], [ownSeed, foreignSeed], "Bootstrap seed 1 (posthog-node/worker) belongs to another image's build"],
      [[], missingSeed, 'Bootstrap requires one configured channel, full seed revision and digest in seed 0 (posthog-node/missing)']
    ]
    for (const [force, bootstrap, expectedError] of cases) {
      external.mockClear()
      options.force = force
      options.bootstrap = bootstrap
      await expect(publishChannels(options)).rejects.toThrow(expectedError)
      expect(external.mock.calls.filter(([executable]) => executable !== 'git')).toEqual([])
    }

    tags.get('workers/worker')!.clear()
    tags.get('node-workers/worker')!.clear()
    external.mockClear()
    options.force = []
    options.bootstrap = ownSeed
    const seeded = await publishChannels(options)
    expect(seeded).toEqual([
      expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'published', tag: frontierTag, digest: frontierDigest})
    ])
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(true)
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-node/worker.json'))).toBe(false)
    expect(tags.get('node-workers/worker')!.size).toBe(0)
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test('namespaced source repository publishes and writes its bootstrap receipt under its full image path', async () => {
    const configured = loadPolicy(twoImagePolicy())
    configured.images['posthog/node'] = configured.images['posthog-node']
    delete configured.images['posthog-node']
    put(POLICY_PATH, yaml.dump(configured))
    const frontier = commit()
    const frontierTag = alias(frontier)
    const frontierDigest = image(frontier)
    tags.set('node-workers/worker', new Map())
    tags.set('node-workers/extra', new Map([[frontierTag, frontierDigest]]))
    build()
    options.repository = 'posthog/node'
    options.bootstrap = {channel: 'posthog/node/worker', revision: frontier, digest: frontierDigest}

    const results = await publishChannels(options)
    expect(results).toEqual([
      expect.objectContaining({channel: 'posthog/node/worker', decision: 'published', tag: frontierTag, digest: frontierDigest})
    ])
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog/node/worker.json'))).toBe(true)
  })

  test.each(['added image', 'changed other filter', 'rebound other destination'])('history ignores %s for the build image channels', async mode => {
    if (mode !== 'added image') {
      put(POLICY_PATH, twoImagePolicy())
      const frontier = commit()
      seed(frontier)
    }
    if (mode === 'added image') put(POLICY_PATH, twoImagePolicy())
    if (mode === 'changed other filter') put(POLICY_PATH, twoImagePolicy(['worker/**'], {}, ['node/**', 'shared-node/**']))
    if (mode === 'rebound other destination') {
      put(POLICY_PATH, twoImagePolicy(['worker/**'], {}, ['node/**'], {
        worker: {repository: 'node-workers/rebound', filter: 'nodeWorker'},
        extra: {repository: 'node-workers/extra', filter: 'nodeExtra'}
      }))
    }
    commit()
    build()

    const results = await publishChannels(options)
    expect(results).toEqual(expect.arrayContaining([
      expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'unchanged'}),
      expect.objectContaining({channel: 'posthog-cloud/other', decision: 'unchanged'})
    ]))
    expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
    expect(tags.get('workers/other')!.has(options.alias)).toBe(false)
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test.each([
    'advance without fingerprint',
    'advance with fingerprint',
    'bootstrap without fingerprint',
    'bootstrap with fingerprint'
  ])('an older policy with only another image behaves as a missing-channel gap: %s', async mode => {
    const onlyOther = loadPolicy(twoImagePolicy())
    delete onlyOther.images['posthog-cloud']
    put(POLICY_PATH, yaml.dump(onlyOther))
    const seedRevision = commit()
    const seedDigest = image(seedRevision)
    const withFingerprint = mode.endsWith('with fingerprint')
    const adoption = withFingerprint ? {bootstrapPolicyDigest: policyDigest(['worker/**'])} : {}
    put(POLICY_PATH, twoImagePolicy(['worker/**'], adoption))
    commit()
    build()

    if (mode.startsWith('advance')) {
      seed(seedRevision)
      const result = (await publishChannels(options)).find(row => row.channel === 'posthog-cloud/worker')
      if (!withFingerprint) {
        expect(result).toMatchObject({decision: 'blocked', reason: expect.stringContaining('missing bootstrapPolicyDigest for historical policy gap')})
        return
      }
      expect(result?.decision).toBe('unchanged')
      put(POLICY_PATH, twoImagePolicy(['worker/**', 'dependency/**'], adoption))
      commit()
      build()
      expect((await publishChannels(options)).find(row => row.channel === 'posthog-cloud/worker')?.decision).toBe('published')
      return
    }

    tags.get('workers/worker')!.clear()
    options.bootstrap = {channel: 'posthog-cloud/worker', revision: seedRevision, digest: seedDigest}
    const result = (await publishChannels(options)).find(row => row.channel === 'posthog-cloud/worker')
    if (!withFingerprint) {
      expect(result).toMatchObject({decision: 'blocked', reason: expect.stringContaining('bootstrapPolicyDigest must match the reviewed current policy')})
      expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(false)
      return
    }
    expect(result).toMatchObject({decision: 'published', outcome: 'present-at-expected-digest', tag: alias(seedRevision), digest: seedDigest})
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(true)
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test.each(['empty destination', 'non-ordered tags'])('automatic first publication seeds a channel without bootstrapPolicyDigest (%s) and then advances normally', async shape => {
    const before = loadPolicy(policy())
    delete before.images['posthog-cloud'].channels.worker
    put(POLICY_PATH, yaml.dump(before))
    const preChannel = commit()
    tags.get('workers/other')!.set(alias(preChannel), image(preChannel))
    const entries = tags.get('workers/worker')!
    entries.clear()
    if (shape === 'non-ordered tags') {
      entries.set('latest', image(preChannel))
      entries.set('r999999999999-ffffff-extra', image(preChannel))
      untagged.get('workers/worker')!.add(image(preChannel, `https://github.com/${CANONICAL_SOURCE_REPOSITORY}`, 'untagged'))
    }

    put(POLICY_PATH, policy(['worker/**']))
    commit()
    build()
    const seedRevision = options.revision
    const seedTag = options.alias
    const seedDigest = options.digest
    external.mockClear()
    const firstResults = await publishChannels(options)
    expectSourceVerifiedBeforePublish(seedDigest, 'workers/worker')
    expect(firstResults).toEqual(expect.arrayContaining([
      expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'published', outcome: 'present-at-expected-digest', tag: seedTag, digest: seedDigest}),
      expect.objectContaining({channel: 'posthog-cloud/other', decision: 'unchanged'})
    ]))
    expect(entries.get(seedTag)).toBe(seedDigest)
    if (shape === 'non-ordered tags') {
      expect(entries.get('latest')).toBe(image(preChannel))
      expect(entries.get('r999999999999-ffffff-extra')).toBe(image(preChannel))
    }
    expect(JSON.parse(readFileSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'), 'utf8'))).toEqual({
      version: 1, sourceRepository: CANONICAL_SOURCE_REPOSITORY, sourceImage: `${options.registry}/${options.repository}`,
      destination: {registry: options.registry, repository: 'workers/worker'}, policyRevision: seedRevision,
      policyDigest: policyDigest(['worker/**']), seedRevision, ordinal: Number(seedTag.slice(1, 13)),
      tag: seedTag, digest: seedDigest, outcome: 'present-at-expected-digest'
    })
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/other.json'))).toBe(false)

    put('unrelated.txt', 'no match')
    commit()
    build()
    const unchangedResults = await publishChannels(options)
    expect(unchangedResults.find(row => row.channel === 'posthog-cloud/worker')?.decision).toBe('unchanged')
    expect(entries.has(options.alias)).toBe(false)

    put('worker/run.py', 'matching change')
    commit()
    build()
    const matchingResults = await publishChannels(options)
    expect(matchingResults.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
      decision: 'published', outcome: 'present-at-expected-digest', tag: options.alias, digest: options.digest
    })
    expect(entries.get(options.alias)).toBe(options.digest)

    put(POLICY_PATH, policy(['worker/**', 'dependency/**']))
    commit()
    build()
    const policyResults = await publishChannels(options)
    expect(policyResults.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
      decision: 'published', outcome: 'present-at-expected-digest', tag: options.alias, digest: options.digest
    })
    expect(entries.get(options.alias)).toBe(options.digest)
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test.each([
    'wrong revision',
    'wrong source',
    'corrupt manifest bytes',
    'copy absent',
    'readback mismatch',
    'receipt write'
  ])('automatic first publication failure blocks only its channel with no receipt: %s', async mode => {
    const entries = tags.get('workers/worker')!
    entries.clear()
    const identityFailure = ['wrong revision', 'wrong source', 'corrupt manifest bytes'].includes(mode)
    put(identityFailure ? 'unrelated.txt' : 'other/file.py', mode)
    commit()
    build()
    if (mode === 'wrong revision') options.digest = image(base)
    if (mode === 'wrong source') options.digest = image(options.revision, 'https://example.invalid/wrong')
    if (mode === 'corrupt manifest bytes') manifests.set(options.digest, JSON.stringify({...JSON.parse(manifests.get(options.digest)!), marker: 'tampered bytes'}))
    if (mode === 'receipt write') mkdirSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'), {recursive: true})
    if (mode === 'copy absent' || mode === 'readback mismatch') {
      const outcome = mode === 'copy absent' ? 'absent' : 'integrity-mismatch'
      external.mockImplementation(async (executable, args, configuration) => {
        if (executable === 'helper' && args[1] === 'publish' && configuration.env?.ECR_REPO === 'workers/worker') {
          writeFileSync(configuration.env.GITHUB_OUTPUT ?? '', `outcome=${outcome}\n`)
          return ''
        }
        return invoke(executable, args, configuration)
      })
    }

    const results = await publishChannels(options)
    const workerRow = results.find(row => row.channel === 'posthog-cloud/worker')
    const otherRow = results.find(row => row.channel === 'posthog-cloud/other')
    expect(workerRow?.decision).toBe('blocked')
    if (mode === 'wrong revision') expect(workerRow?.reason).toContain('posthog-cloud/worker: Error: Image revision differs')
    if (mode === 'wrong source') expect(workerRow?.reason).toContain('posthog-cloud/worker: Error: posthog-cloud: invalid canonical source/revision metadata')
    if (mode === 'corrupt manifest bytes') expect(workerRow?.reason).toContain('posthog-cloud/worker: Error: Manifest digest mismatch')
    if (mode === 'copy absent') expect(workerRow).toMatchObject({outcome: 'absent', reason: 'attempt 1 (absent)\nattempt 2 (absent)'})
    if (mode === 'readback mismatch') expect(workerRow).toMatchObject({outcome: 'integrity-mismatch'})
    if (mode === 'receipt write') expect(workerRow?.reason).toMatch(/^posthog-cloud\/worker: Error: EISDIR/)
    expect(otherRow?.decision).toBe(identityFailure ? 'unchanged' : 'published')
    expect(entries.has(options.alias)).toBe(mode === 'receipt write')
    if (mode !== 'receipt write') expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(false)
    if (!identityFailure) expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/other.json'))).toBe(false)
    expect(JSON.parse(readFileSync(path.join(options.evidence, 'results.json'), 'utf8'))).toEqual(results)
  })

  test('force key for an empty destination runs automatic first publication once and writes its receipt', async () => {
    const entries = tags.get('workers/worker')!
    entries.clear()
    put('unrelated.txt', 'forced empty')
    commit()
    build()
    options.force = ['posthog-cloud/worker']

    options.digest = image(base)
    const badResults = await publishChannels(options)
    expect(badResults.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
      decision: 'blocked', reason: expect.stringContaining('Image revision differs')
    })
    expect(entries.size).toBe(0)
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(false)

    build()
    external.mockClear()
    const results = await publishChannels(options)
    expect(results).toEqual(expect.arrayContaining([
      expect.objectContaining({channel: 'posthog-cloud/worker', decision: 'published', outcome: 'present-at-expected-digest', tag: options.alias, digest: options.digest}),
      expect.objectContaining({channel: 'posthog-cloud/other', decision: 'unchanged'})
    ]))
    expect(external.mock.calls.filter(([executable, args]) => executable === 'helper' && args[1] === 'publish')).toHaveLength(1)
    expect(entries.get(options.alias)).toBe(options.digest)
    expect(JSON.parse(readFileSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'), 'utf8'))).toEqual({
      version: 1, sourceRepository: CANONICAL_SOURCE_REPOSITORY, sourceImage: `${options.registry}/${options.repository}`,
      destination: {registry: options.registry, repository: 'workers/worker'}, policyRevision: options.revision,
      policyDigest: policyDigest(['worker/**']), seedRevision: options.revision, ordinal: Number(options.alias.slice(1, 13)),
      tag: options.alias, digest: options.digest, outcome: 'present-at-expected-digest'
    })
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test('two builds that both find an empty destination leave both tags and later builds advance from the higher tag', async () => {
    const entries = tags.get('workers/worker')!
    entries.clear()
    put('unrelated.txt', 'first build')
    const first = commit()
    const firstTag = alias(first)
    const firstDigest = image(first)
    put('worker/run.py', 'second build matches worker')
    const second = commit()
    const secondTag = alias(second)
    const secondDigest = image(second)

    const firstRepo = mkdtempSync(path.join(tmpdir(), 'shared-image-first-'))
    try {
      execFileSync('git', ['clone', '--quiet', repo, firstRepo], {stdio: ['ignore', 'pipe', 'pipe']})
      execFileSync('git', ['-C', firstRepo, 'checkout', '--quiet', '--detach', first], {stdio: ['ignore', 'pipe', 'pipe']})
      const bothListed = latch()
      let workerListings = 0
      external.mockImplementation(async (executable, args, configuration) => {
        if (executable === 'aws' && args[1] === 'list-images' && args[args.indexOf('--repository-name') + 1] === 'workers/worker') {
          const response = await invoke(executable, args, configuration)
          workerListings++
          if (workerListings === 2) bothListed.release()
          return response
        }
        if (executable === 'helper' && args[1] === 'publish' && configuration.env?.ECR_REPO === 'workers/worker') {
          await bothListed.done
        }
        return invoke(executable, args, configuration)
      })

      const firstOptions: PublisherOptions = {
        ...options, cwd: firstRepo, revision: first, digest: firstDigest, alias: firstTag,
        evidence: path.join(firstRepo, 'evidence')
      }
      const secondOptions: PublisherOptions = {
        ...options, revision: second, digest: secondDigest, alias: secondTag
      }
      const [firstResults, secondResults] = await Promise.all([publishChannels(firstOptions), publishChannels(secondOptions)])
      expect(firstResults.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
        decision: 'published', outcome: 'present-at-expected-digest', tag: firstTag, digest: firstDigest
      })
      expect(secondResults.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
        decision: 'published', outcome: 'present-at-expected-digest', tag: secondTag, digest: secondDigest
      })
      expect(entries.get(firstTag)).toBe(firstDigest)
      expect(entries.get(secondTag)).toBe(secondDigest)
      expect(JSON.parse(readFileSync(path.join(firstOptions.evidence, 'bootstrap/posthog-cloud/worker.json'), 'utf8'))).toMatchObject({
        seedRevision: first, tag: firstTag, digest: firstDigest
      })
      expect(JSON.parse(readFileSync(path.join(secondOptions.evidence, 'bootstrap/posthog-cloud/worker.json'), 'utf8'))).toMatchObject({
        seedRevision: second, tag: secondTag, digest: secondDigest
      })
    } finally {
      rmSync(firstRepo, {recursive: true, force: true})
    }

    external.mockImplementation(invoke)
    put('unrelated2.txt', 'third build')
    commit()
    build()
    const thirdResults = await publishChannels(options)
    expect(thirdResults.find(row => row.channel === 'posthog-cloud/worker')?.decision).toBe('unchanged')
    expect(entries.has(options.alias)).toBe(false)
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test('re-running an older build against an empty destination seeds that build and the next master build advances from it', async () => {
    const entries = tags.get('workers/worker')!
    entries.clear()
    put('unrelated.txt', 'older build')
    const older = commit()
    put('unrelated2.txt', 'master without match')
    commit()

    git('checkout', '--detach', older)
    build()
    const olderTag = options.alias
    const olderDigest = options.digest
    const olderResults = await publishChannels(options)
    expect(olderResults.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
      decision: 'published', outcome: 'present-at-expected-digest', tag: olderTag, digest: olderDigest
    })
    expect(entries.get(olderTag)).toBe(olderDigest)
    expect(JSON.parse(readFileSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'), 'utf8'))).toMatchObject({
      seedRevision: older, tag: olderTag, digest: olderDigest, outcome: 'present-at-expected-digest'
    })

    git('checkout', 'main')
    build()
    const masterUnchanged = await publishChannels(options)
    expect(masterUnchanged.find(row => row.channel === 'posthog-cloud/worker')?.decision).toBe('unchanged')
    expect(entries.has(options.alias)).toBe(false)

    put('worker/run.py', 'master match')
    commit()
    build()
    const masterPublished = await publishChannels(options)
    expect(masterPublished.find(row => row.channel === 'posthog-cloud/worker')).toMatchObject({
      decision: 'published', outcome: 'present-at-expected-digest', tag: options.alias, digest: options.digest
    })
    expect(entries.get(options.alias)).toBe(options.digest)
  }, MULTI_PUBLISH_TIMEOUT_MS)

  test('reuses first-parent count walks across channels sharing a frontier revision', async () => {
    const names = ['one', 'two', 'three', 'four']
    channelPolicy(names)
    const frontier = commit()
    const frontierTag = alias(frontier)
    const frontierDigest = image(frontier)
    for (const name of names) tags.set(`workers/${name}`, new Map([[frontierTag, frontierDigest]]))
    put('worker/run.py', 'changed')
    commit()
    build()
    options.budgets.concurrency = 1
    external.mockClear()

    const results = await publishChannels(options)
    expect(results).toHaveLength(4)
    for (const name of names) {
      expect(results).toContainEqual(expect.objectContaining({channel: `posthog-cloud/${name}`, decision: 'published'}))
    }
    const walks = external.mock.calls
      .filter(([executable, args]) => executable === 'git' && args[0] === 'rev-list' && args.includes('--first-parent') && args.includes('--count'))
      .map(([, args]) => args[args.length - 1])
    expect(walks).toEqual([options.revision, frontier])
  })

  test('concurrent alias callers for one revision share one in-flight count walk', async () => {
    put('worker/run.py', 'changed')
    const head = commit()
    build()
    const history = new SourceHistory(repo, {...options.budgets, retryDelaysMs: [0, 0]})
    const walkStarted = latch()
    const walkRelease = latch()
    let walks = 0
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'git' && args[0] === 'rev-list' && args.includes('--first-parent') && args.includes('--count')) {
        walks++
        walkStarted.release()
        await walkRelease.done
      }
      return invoke(executable, args, configuration)
    })

    const pending = [history.alias(head), history.alias(head), history.alias(head)]
    await walkStarted.done
    walkRelease.release()
    expect(await Promise.all(pending)).toEqual([alias(head), alias(head), alias(head)])
    expect(walks).toBe(1)
  })

  test('a failed alias walk is not cached for the next caller', async () => {
    put('worker/run.py', 'changed')
    const head = commit()
    build()
    const history = new SourceHistory(repo, {...options.budgets, retryDelaysMs: [0, 0]})
    let attempts = 0
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'git' && args[0] === 'rev-list' && args.includes('--first-parent') && args.includes('--count')) {
        attempts++
        if (attempts === 1) throw new Error('git: timed out')
      }
      return invoke(executable, args, configuration)
    })

    await expect(history.alias(head)).rejects.toThrow('git: timed out')
    await expect(history.alias(head)).resolves.toBe(alias(head))
    await expect(history.alias(head)).resolves.toBe(alias(head))
    expect(attempts).toBe(2)
  })

  test('shares one source identity read across publishing channels', async () => {
    const names = ['one', 'two']
    channelPolicy(names)
    put('worker/run.py', 'changed')
    commit()
    build()
    for (const name of names) tags.set(`workers/${name}`, new Map())
    options.budgets.concurrency = 2
    const sourceTarget = `${options.registry}/${options.repository}@${options.digest}`
    const sourceStarted = latch()
    const bothListed = latch()
    const sourceRelease = latch()
    let listed = 0
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'aws' && args[1] === 'list-images') {
        const response = await invoke(executable, args, configuration)
        listed++
        if (listed === names.length) bothListed.release()
        return response
      }
      if (executable === 'client' && args[0] === 'manifest' && args[1] === 'get' && args[2] === sourceTarget) {
        sourceStarted.release()
        await sourceRelease.done
      }
      return invoke(executable, args, configuration)
    })

    const run = publishChannels(options)
    await Promise.race([Promise.all([sourceStarted.done, bothListed.done]), run])
    await new Promise(resolve => setImmediate(resolve))
    sourceRelease.release()
    const results = await run
    expect(results).toHaveLength(2)
    for (const name of names) {
      expect(results).toContainEqual(expect.objectContaining({channel: `posthog-cloud/${name}`, decision: 'published'}))
      expect(tags.get(`workers/${name}`)!.get(options.alias)).toBe(options.digest)
    }
    const identityCalls = external.mock.calls.filter(([executable, args]) => executable === 'client' && args[0] === 'manifest' && args[1] === 'get')
    expect(identityCalls.filter(([, args]) => args[2] === sourceTarget)).toHaveLength(1)
  })

  test('an expired channel starts no shared source identity read after its history comparison resolves', async () => {
    channelPolicy(['worker'])
    const frontier = commit()
    tags.set('workers/worker', new Map([[alias(frontier), image(frontier)]]))
    put('worker/run.py', 'changed')
    commit()
    build()
    options.budgets.channelMs = 10000
    const sourceTarget = `${options.registry}/${options.repository}@${options.digest}`
    const comparisonStarted = latch()
    const comparisonRelease = latch()
    let comparisonRead: Promise<string> | undefined
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'git' && args.includes('--name-status')) {
        comparisonStarted.release()
        comparisonRead = hold('git', configuration, comparisonRelease.done).then(() => invoke(executable, args, configuration))
        return comparisonRead
      }
      return invoke(executable, args, configuration)
    })
    controlTime()
    const channelDeadline = Date.now() + options.budgets.channelMs
    const run = publishChannels(options)
    await Promise.race([comparisonStarted.done, run])
    await jest.advanceTimersByTimeAsync(channelDeadline - Date.now())
    comparisonRelease.release()
    const results = await run
    expect(await comparisonRead).toContain('worker/run.py')
    await new Promise(resolve => setImmediate(resolve))
    expect(results).toEqual([
      {channel: 'posthog-cloud/worker', decision: 'blocked', reason: 'posthog-cloud/worker: Error: posthog-cloud/worker: channel deadline reached'}
    ])
    expect(external.mock.calls.filter(([executable, args]) => executable === 'client' && args[0] === 'manifest' && args[1] === 'get' && args[2] === sourceTarget)).toEqual([])
    expect(tags.get('workers/worker')!.has(options.alias)).toBe(false)
  })

  test('an already-present bootstrap seed whose destination identity finishes at the deadline stays present and writes its receipt', async () => {
    put('unrelated.txt', 'later build')
    commit()
    build()
    const seedTag = alias(base)
    const seedDigest = image(base)
    tags.set('workers/worker', new Map([[seedTag, seedDigest]]))
    options.bootstrap = {channel: 'posthog-cloud/worker', revision: base, digest: seedDigest}
    options.budgets.channelMs = 10000
    const destinationTarget = `${options.registry}/workers/worker@${seedDigest}`
    controlTime()
    const channelDeadline = Date.now() + options.budgets.channelMs
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'client' && args[0] === 'manifest' && args[1] === 'get' && args[2] === destinationTarget) {
        const raw = await invoke(executable, args, configuration)
        jest.setSystemTime(channelDeadline)
        return raw
      }
      return invoke(executable, args, configuration)
    })

    const results = await publishChannels(options)
    expect(results).toEqual([
      expect.objectContaining({
        channel: 'posthog-cloud/worker', decision: 'present', outcome: 'present-at-expected-digest', tag: seedTag, digest: seedDigest
      })
    ])
    expect(existsSync(path.join(options.evidence, 'bootstrap/posthog-cloud/worker.json'))).toBe(true)
  })

  test('a shared source identity read outlasting one channel still serves a later channel and copies nothing for the expired channel', async () => {
    channelPolicy(['early', 'present', 'late'])
    const frontier = commit()
    put('worker/run.py', 'changed')
    commit()
    build()
    for (const name of ['early', 'late']) tags.set(`workers/${name}`, new Map([[alias(frontier), image(frontier)]]))
    tags.set('workers/present', new Map([[options.alias, options.digest]]))
    options.budgets.channelMs = 10000
    const sourceTarget = `${options.registry}/${options.repository}@${options.digest}`
    const sourceRead = latch()
    const sourceStarted = latch()
    const present = latch()
    const lateFrontierRead = latch()
    external.mockImplementation(async (executable, args, configuration) => {
      const repository = args[args.indexOf('--repository-name') + 1]
      if (executable === 'aws' && repository === 'workers/present') await hold('aws', configuration, present.done)
      if (executable === 'client' && args[0] === 'manifest' && args[1] === 'get') {
        if (args[2] === sourceTarget) {
          sourceStarted.release()
          await hold('client', configuration, sourceRead.done)
        }
        if (args[2].startsWith(`${options.registry}/workers/late@`)) lateFrontierRead.release()
      }
      return invoke(executable, args, configuration)
    })
    const stderr = jest.spyOn(process.stderr, 'write').mockImplementation(() => true)
    controlTime()
    try {
      const earlyDeadline = Date.now() + options.budgets.channelMs
      const run = publishChannels(options)
      await Promise.race([sourceStarted.done, run])
      jest.advanceTimersByTime(options.budgets.channelMs / 2)
      present.release()
      await Promise.race([lateFrontierRead.done, run])
      await jest.advanceTimersByTimeAsync(earlyDeadline - Date.now())
      sourceRead.release()
      const results = await run
      await new Promise(resolve => setImmediate(resolve))
      expect(results).toContainEqual({channel: 'posthog-cloud/early', decision: 'blocked', reason: 'posthog-cloud/early: Error: posthog-cloud/early: channel deadline reached'})
      expect(results).toContainEqual(expect.objectContaining({channel: 'posthog-cloud/late', decision: 'published', tag: options.alias}))
      expect(tags.get('workers/late')!.get(options.alias)).toBe(options.digest)
      expect(tags.get('workers/early')!.has(options.alias)).toBe(false)
      expect(external.mock.calls.filter(([executable, args]) => executable === 'client' && args[0] === 'manifest' && args[1] === 'get' && args[2] === sourceTarget)).toHaveLength(1)
      expect(external.mock.calls.filter(([executable, args, configuration]) => executable === 'helper' && args[1] === 'publish' && configuration.env?.ECR_REPO === 'workers/early' && configuration.timeoutMs > 0)).toEqual([])
    } finally { stderr.mockRestore() }
  })

  test('a failed source identity read is retried by the next channel', async () => {
    const names = ['one', 'two']
    channelPolicy(names)
    const frontier = commit()
    const frontierTag = alias(frontier)
    const frontierDigest = image(frontier)
    for (const name of names) tags.set(`workers/${name}`, new Map([[frontierTag, frontierDigest]]))
    put('worker/run.py', 'changed')
    commit()
    build()
    options.budgets.concurrency = 1
    const sourceTarget = `${options.registry}/${options.repository}@${options.digest}`
    let sourceReads = 0
    external.mockImplementation(async (executable, args, configuration) => {
      if (executable === 'client' && args[0] === 'manifest' && args[1] === 'get' && args[2] === sourceTarget) {
        sourceReads++
        if (sourceReads === 1) throw new Error('client: timed out')
      }
      return invoke(executable, args, configuration)
    })

    const results = await publishChannels(options)
    expect(results).toContainEqual(expect.objectContaining({
      channel: 'posthog-cloud/one', decision: 'blocked', reason: expect.stringContaining('client: timed out')
    }))
    expect(results).toContainEqual(expect.objectContaining({channel: 'posthog-cloud/two', decision: 'published'}))
    expect(sourceReads).toBe(2)
  })

  test('a source image with the wrong revision blocks every publishing channel using one source identity read', async () => {
    const names = ['one', 'two', 'three']
    channelPolicy(names)
    const frontier = commit()
    const frontierTag = alias(frontier)
    const frontierDigest = image(frontier)
    for (const name of names) tags.set(`workers/${name}`, new Map([[frontierTag, frontierDigest]]))
    put('worker/run.py', 'changed')
    commit()
    build()
    options.digest = image(frontier)
    options.budgets.concurrency = 2
    external.mockClear()

    const results = await publishChannels(options)
    expect(results).toHaveLength(3)
    for (const name of names) {
      expect(results).toContainEqual({
        channel: `posthog-cloud/${name}`,
        decision: 'blocked',
        reason: expect.stringContaining('Image revision differs from approved source identity')
      })
      expect(tags.get(`workers/${name}`)!.has(options.alias)).toBe(false)
    }
    const sourceTarget = `${options.registry}/${options.repository}@${options.digest}`
    expect(external.mock.calls.filter(([executable, args]) => executable === 'client' && args[0] === 'manifest' && args[1] === 'get' && args[2] === sourceTarget)).toHaveLength(1)
  })

  test('a bootstrap seed reads its own digest and destination identity instead of reusing the current build source read', async () => {
    const names = ['current', 'older', 'present']
    channelPolicy(names)
    const older = commit()
    const olderTag = alias(older)
    const olderDigest = image(older)
    put('worker/run.py', 'later')
    commit()
    build()
    tags.set('workers/current', new Map())
    tags.set('workers/older', new Map())
    tags.set('workers/present', new Map([[olderTag, olderDigest]]))
    options.budgets.concurrency = 1
    options.bootstrap = [
      {channel: 'posthog-cloud/current', revision: options.revision, digest: options.digest},
      {channel: 'posthog-cloud/older', revision: older, digest: olderDigest},
      {channel: 'posthog-cloud/present', revision: older, digest: olderDigest}
    ]
    external.mockClear()

    const results = await publishChannels(options)
    expect(results).toEqual([
      expect.objectContaining({channel: 'posthog-cloud/current', decision: 'published', tag: options.alias, digest: options.digest}),
      expect.objectContaining({channel: 'posthog-cloud/older', decision: 'published', tag: olderTag, digest: olderDigest}),
      expect.objectContaining({channel: 'posthog-cloud/present', decision: 'present', tag: olderTag, digest: olderDigest})
    ])
    const identityTargets = external.mock.calls
      .filter(([executable, args]) => executable === 'client' && args[0] === 'manifest' && args[1] === 'get')
      .map(([, args]) => args[2])
    expect(identityTargets).toEqual([
      `${options.registry}/${options.repository}@${options.digest}`,
      `${options.registry}/${options.repository}@${olderDigest}`,
      `${options.registry}/workers/present@${olderDigest}`
    ])
  })
})
