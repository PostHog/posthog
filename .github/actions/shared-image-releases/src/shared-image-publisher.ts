import {mkdirSync, writeFileSync} from 'fs'
import * as path from 'path'
import {SourceHistory, HistoryBudgets} from './shared-image-history'
import {
  copyAttemptSeconds, ImageIdentity, Outcome, Publication, publishTimeoutMs, readTimeoutMs, RegistryBudgets, ReleaseRegistry
} from './shared-image-registry'
import {
  bindChannels, CANONICAL_SOURCE_REPOSITORY, Channel,
  Filter, ImageBinding, Policy, policyDigest, ORDERED_ALIAS, DIGEST, REVISION
} from './shared-image'

export interface PublisherBudgets extends Omit<HistoryBudgets, 'retryDelaysMs'>, RegistryBudgets {
  retryDelaysMs?: number[]
  concurrency: number
  totalMs: number
  channelMs: number
}
export interface Bootstrap {
  channel: string
  revision: string
  digest: string
}
export interface PublisherOptions {
  cwd: string
  revision: string
  digest: string
  alias: string
  repository: string
  registry: string
  force: string[]
  bootstrap?: Bootstrap | Bootstrap[]
  budgets: PublisherBudgets
  regctl: string
  helper: string
  evidence: string
  policyPath?: string
}
export interface ChannelResult {
  channel: string
  decision: 'published' | 'unchanged' | 'older-revision' | 'blocked' | 'present'
  outcome?: Outcome
  reason?: string
  tag?: string
  digest?: string
}

export function channelKeys(policy: Policy): string[] {
  return Object.entries(policy.images).flatMap(([image, definition]) => Object.keys(definition.channels).map(channel => `${image}/${channel}`))
}

export function validateRequests(
  policy: Policy, force: unknown, bootstrap: unknown, ownKeys: readonly string[]
): {force: string[]; bootstrap?: Bootstrap[]} {
  const configured = new Set(channelKeys(policy))
  const own = new Set(ownKeys)
  if (!Array.isArray(force) || force.some(key => typeof key !== 'string' || !configured.has(key))) {
    throw new Error(`Force requires explicit configured channel keys: ${JSON.stringify(force)}`)
  }
  const foreignForce = force.find(key => !own.has(key))
  if (foreignForce !== undefined) {
    throw new Error(`Force channel ${foreignForce} belongs to another image's build`)
  }
  if (bootstrap === undefined) return {force}
  const seeds: unknown[] = Array.isArray(bootstrap) ? bootstrap : [bootstrap]
  if (!seeds.length) throw new Error('Bootstrap requires at least one seed')
  if (force.length) throw new Error('Bootstrap requires an empty force list')
  const named = new Set<string>()
  seeds.forEach((value, index) => {
    const seed = value as Bootstrap
    if (!seed || typeof seed !== 'object' || Object.keys(seed).sort().join(',') !== 'channel,digest,revision' ||
        typeof seed.channel !== 'string' || typeof seed.revision !== 'string' || typeof seed.digest !== 'string' ||
        !configured.has(seed.channel) || !REVISION.test(seed.revision) || !DIGEST.test(seed.digest)) {
      throw new Error(`Bootstrap requires one configured channel, full seed revision and digest in seed ${index}${typeof seed?.channel === 'string' ? ` (${seed.channel})` : ''}`)
    }
    if (!own.has(seed.channel)) {
      throw new Error(`Bootstrap seed ${index} (${seed.channel}) belongs to another image's build`)
    }
    if (named.has(seed.channel)) throw new Error(`Bootstrap requires each channel once: seed ${index} repeats ${seed.channel}`)
    named.add(seed.channel)
  })
  return {force, bootstrap: seeds as Bootstrap[]}
}

function selectedPolicy(policy: Policy | undefined, image: string, name: string, current: Channel): string | undefined {
  const channel = policy?.images[image]?.channels[name]
  if (!channel || !policy) return undefined
  if (channel.bootstrapPolicyDigest !== undefined && channel.bootstrapPolicyDigest !== current.bootstrapPolicyDigest) {
    throw new Error(`${image}/${name}: bootstrapPolicyDigest cannot change after adoption`)
  }
  if (channel.repository !== current.repository) throw new Error(`${image}/${name}: historical destination changed`)
  return policyDigest(policy.filters[channel.filter])
}

function policyChanged(policies: (Policy | undefined)[], image: string, name: string, channel: Channel): boolean {
  let seen = false
  const digests = policies.map(policy => {
    const digest = selectedPolicy(policy, image, name, channel)
    if (digest) seen = true
    if (!seen) {
      if (!channel.bootstrapPolicyDigest) throw new Error(`${image}/${name}: missing bootstrapPolicyDigest for historical policy gap`)
      return channel.bootstrapPolicyDigest
    }
    return digest
  })
  return digests.some(digest => digest !== digests[0])
}

interface ResolvedChannel {
  image: string
  name: string
  key: string
  channel: Channel
  destination: ImageBinding
  source: ImageBinding
}

interface ChannelContext {
  options: PublisherOptions
  policy: Policy
  history: SourceHistory
  sourceIdentity: (source: ImageBinding, digest: string) => Promise<ImageIdentity>
}

interface ChannelEvaluation {
  result: ChannelResult
  seedRevision?: string
}

async function copyVerified(
  selected: ResolvedChannel,
  context: ChannelContext,
  registry: ReleaseRegistry,
  bound: ChannelBound,
  revision: string,
  digest: string,
  tag: string,
  existing?: Publication
): Promise<ChannelResult> {
  if (Date.now() >= bound.deadline) throw new Error(`${selected.key}: ${bound.reached}`)
  await verifyImage(
    existing
      ? registry.identity(selected.destination.registry, selected.destination.repository, digest)
      : context.sourceIdentity(selected.source, digest),
    revision
  )
  if (Date.now() >= bound.deadline) throw new Error(`${selected.key}: ${bound.reached}`)
  const publicationResult = existing ?? await registry.publish(selected.source, selected.destination, digest, tag)
  return publication(selected.key, publicationResult, tag, digest, Boolean(existing))
}

async function bootstrapChannel(selected: ResolvedChannel, seed: Bootstrap, context: ChannelContext, registry: ReleaseRegistry, bound: ChannelBound): Promise<ChannelEvaluation> {
  const {image, name, key, channel, destination} = selected
  const {options, policy, history} = context
  const inventory = await registry.list(destination)
  const tag = await history.alias(seed.revision)
  if (await history.relation(seed.revision, options.revision) === 'older') throw new Error(`${key}: seed is newer than the executing revision`)
  const seedPolicy = await history.policyAt(seed.revision)
  const seedPolicyDigest = selectedPolicy(seedPolicy, image, name, channel)
  const existing = inventory.nonempty ? await registry.read(destination, tag, seed.digest) : undefined
  if (existing && existing.outcome !== 'present-at-expected-digest') {
    throw new Error(`${key}: ${existing.outcome === 'integrity-mismatch' ? 'seed digest conflict' : existing.outcome === 'absent' ? 'seed missing in nonempty destination' : `seed readback unavailable: ${existing.reason ?? 'unknown'}`}`)
  }
  if (!existing && seedPolicyDigest === undefined &&
      channel.bootstrapPolicyDigest !== policyDigest(policy.filters[channel.filter])) {
    throw new Error(`${key}: bootstrapPolicyDigest must match the reviewed current policy`)
  }
  return {result: await copyVerified(selected, context, registry, bound, seed.revision, seed.digest, tag, existing), seedRevision: seed.revision}
}

function writeReceipt(selected: ResolvedChannel, seedRevision: string, tag: string, digest: string, context: ChannelContext): void {
  const {image, name, channel, destination, source} = selected
  const {options, policy} = context
  const receipt = {
    version: 1, sourceRepository: CANONICAL_SOURCE_REPOSITORY, sourceImage: `${source.registry}/${source.repository}`,
    destination, policyRevision: options.revision, policyDigest: policyDigest(policy.filters[channel.filter]),
    seedRevision, ordinal: Number(tag.slice(1, 13)), tag, digest, outcome: 'present-at-expected-digest'
  }
  const file = path.join(options.evidence, 'bootstrap', image, `${name}.json`)
  mkdirSync(path.dirname(file), {recursive: true})
  writeFileSync(file, JSON.stringify(receipt, null, 2) + '\n')
}

async function advanceChannel(selected: ResolvedChannel, force: string[], context: ChannelContext, registry: ReleaseRegistry, bound: ChannelBound): Promise<ChannelEvaluation> {
  const {image, name, key, channel, destination} = selected
  const {options, policy, history} = context
  const inventory = await registry.list(destination)
  const frontier = [...inventory.tags].filter(tag => ORDERED_ALIAS.test(tag)).sort().pop()
  if (!frontier) {
    return {
      result: await copyVerified(selected, context, registry, bound, options.revision, options.digest, options.alias),
      seedRevision: options.revision
    }
  }
  const readback = await registry.read(destination, frontier, options.digest)
  if (readback.outcome === 'unknown') throw new Error(`${key}: frontier readback unavailable: ${readback.reason ?? 'unknown'}`)
  const digest = readback.digest
  if (!digest) throw new Error(`${key}: frontier disappeared during readback`)
  const identity = await registry.identity(destination.registry, destination.repository, digest)
  if (await history.alias(identity.revision) !== frontier) throw new Error(`${key}: frontier ordinal mismatch`)
  const relation = await history.relation(identity.revision, options.revision)
  if (relation === 'older') return {result: {channel: key, decision: 'older-revision'}}
  if (relation === 'equal') {
    return {result: publication(key, readback, frontier, options.digest, true)}
  }
  const comparison = await history.compare(identity.revision, options.revision)
  const changed = policyChanged(comparison.policies, image, name, channel)
  const matches = new Filter(JSON.stringify({channel: policy.filters[channel.filter]})).match(comparison.files).channel.length > 0
  if (!changed && !matches && !force.includes(key)) return {result: {channel: key, decision: 'unchanged'}}
  return {result: await copyVerified(selected, context, registry, bound, options.revision, options.digest, options.alias)}
}

export async function publishChannels(options: PublisherOptions): Promise<ChannelResult[]> {
  if (!/^[0-9]{12}\.dkr\.ecr\.[a-z]{2}(?:-[a-z]+)+-[0-9]+\.amazonaws\.com$/.test(options.registry)) throw new Error('Invalid authenticated ECR registry hostname')
  const {budgets} = options
  for (const name of ['fetchMs', 'comparisonMs', 'maxBuffer', 'registryMs', 'copySeconds', 'readbackSeconds', 'concurrency', 'totalMs', 'channelMs'] as const) {
    const value = budgets[name]
    if (!Number.isSafeInteger(value) || value <= 0) throw new Error(`Invalid publisher budget: ${name}`)
  }
  const retryDelaysMs = budgets.retryDelaysMs === undefined ? [5000, 15000] : budgets.retryDelaysMs
  if (!Array.isArray(retryDelaysMs) || retryDelaysMs.length !== 2 || !retryDelaysMs.every(delay => Number.isSafeInteger(delay) && delay >= 0)) {
    throw new Error('Invalid publisher budget: retryDelaysMs')
  }
  const deadline = Date.now() + budgets.totalMs
  const history = new SourceHistory(options.cwd, {...budgets, retryDelaysMs: [retryDelaysMs[0], retryDelaysMs[1]]}, deadline, options.policyPath)
  await history.verify(options.revision)
  if (await history.alias(options.revision) !== options.alias) throw new Error('Built ordered alias differs from verified source history')
  if (!DIGEST.test(options.digest)) throw new Error('Expected successful build digest')
  const policy = await history.current(options.revision)
  const bindings = bindChannels(policy, options.repository)
  const channels = Object.entries(bindings).flatMap(([image, imageBindings]) =>
    Object.entries(imageBindings).map(([name, destination]) => ({
      image, name, channel: policy.images[image].channels[name], key: `${image}/${name}`,
      destination: {...destination, registry: options.registry},
      source: {repository: options.repository, registry: options.registry}
    }))
  )
  const requests = validateRequests(policy, options.force, options.bootstrap, channels.map(channel => channel.key))
  const seeds = new Map<string, Bootstrap>(requests.bootstrap?.map(seed => [seed.channel, seed]))
  const selected = requests.bootstrap ? channels.filter(channel => seeds.has(channel.key)) : channels
  const results: ChannelResult[] = []
  let sharedRegistry: ReleaseRegistry | undefined
  const sourceIdentities = new Map<string, Promise<ImageIdentity>>()
  const sourceIdentity = (source: ImageBinding, digest: string): Promise<ImageIdentity> => {
    const key = `${source.registry}/${source.repository}@${digest}`
    let read = sourceIdentities.get(key)
    if (!read) {
      sharedRegistry ??= new ReleaseRegistry(options.cwd, options.regctl, options.helper, budgets, deadline)
      read = sharedRegistry.identity(source.registry, source.repository, digest).catch(error => {
        sourceIdentities.delete(key)
        throw error
      })
      sourceIdentities.set(key, read)
    }
    return read
  }
  const context: ChannelContext = {options, policy, history, sourceIdentity}
  let next = 0
  const worker = async (): Promise<void> => {
    while (next < selected.length) {
      const channel = selected[next++]
      const bound = channelBound(deadline, budgets.channelMs)
      const seed = seeds.get(channel.key)
      let result: ChannelResult
      try {
        const registry = new ReleaseRegistry(options.cwd, options.regctl, options.helper, budgets, bound.deadline)
        const evaluation = await untilDeadline(channel.key, bound, () => seed
          ? bootstrapChannel(channel, seed, context, registry, bound)
          : advanceChannel(channel, requests.force, context, registry, bound))
        result = evaluation.result
        if (evaluation.seedRevision && result.outcome === 'present-at-expected-digest' && result.tag && result.digest) {
          writeReceipt(channel, evaluation.seedRevision, result.tag, result.digest, context)
        }
      } catch (error) {
        result = {channel: channel.key, decision: 'blocked', reason: `${channel.key}: ${String(error)}`}
      }
      results.push(result)
      process.stdout.write(JSON.stringify(result) + '\n')
    }
  }
  await Promise.all(Array.from({length: Math.min(budgets.concurrency, selected.length)}, worker))
  mkdirSync(options.evidence, {recursive: true})
  writeFileSync(path.join(options.evidence, 'results.json'), JSON.stringify(results, null, 2) + '\n')
  return results
}

interface ChannelBound {
  deadline: number
  reached: string
}

// Budget for advanceChannel assuming one inventory page (at most 1,000 tags).
// Channels that paginate further remain bounded by channelBound.
const ADVANCE_INVENTORY_PAGES = 1
const ADVANCE_FRONTIER_READS = 1
const ADVANCE_IDENTITY_READS = 2

export function channelRegistryBudgetMs(budgets: Pick<RegistryBudgets, 'registryMs' | 'copySeconds' | 'readbackSeconds'>): number {
  const publishMs = copyAttemptSeconds(budgets.copySeconds)
    .reduce((sum, seconds) => sum + publishTimeoutMs(seconds, budgets.readbackSeconds), 0)
  return (ADVANCE_INVENTORY_PAGES + ADVANCE_IDENTITY_READS) * budgets.registryMs
    + ADVANCE_FRONTIER_READS * readTimeoutMs(budgets)
    + publishMs
}

function channelBound(actionDeadline: number, channelMs: number): ChannelBound {
  const allowance = Date.now() + channelMs
  return allowance < actionDeadline
    ? {deadline: allowance, reached: 'channel deadline reached'}
    : {deadline: actionDeadline, reached: 'action total reached'}
}

async function untilDeadline<T>(key: string, bound: ChannelBound, work: () => Promise<T>): Promise<T> {
  const reached = new Error(`${key}: ${bound.reached}`)
  if (Date.now() >= bound.deadline) throw reached
  let timer: NodeJS.Timeout | undefined
  const expired = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(reached), bound.deadline - Date.now())
  })
  try {
    return await Promise.race([work(), expired])
  } finally {
    clearTimeout(timer)
  }
}

async function verifyImage(identityRead: Promise<ImageIdentity>, revision: string): Promise<void> {
  const identity = await identityRead
  if (identity.revision !== revision) throw new Error('Image revision differs from approved source identity')
}

function publication(channel: string, result: Publication, tag: string, digest: string, present = false): ChannelResult {
  return {
    channel, decision: result.outcome === 'present-at-expected-digest' ? present ? 'present' : 'published' : 'blocked',
    outcome: result.outcome, tag, digest, ...(result.reason ? {reason: result.reason} : {})
  }
}
