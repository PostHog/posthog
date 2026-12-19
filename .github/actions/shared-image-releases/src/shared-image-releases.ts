import {createHash} from 'crypto'
import {isEcrRepositoryPath, Paths, Policy} from '../../paths-filter/src/shared-image-policy'

export const CANONICAL_SOURCE_REPOSITORY = 'PostHog/posthog'

export const POLICY_PATH = '.github/shared-image-releases.yaml'
export const ORDERED_ALIAS = /^r([0-9]{12})-([0-9a-f]{6})$/
export const REVISION = /^[0-9a-f]{40}$/
export const DIGEST = /^sha256:[0-9a-f]{64}$/

export interface DestinationBinding {
  repository: string
}
export interface ImageBinding extends DestinationBinding {
  registry: string
}
export type ChannelBindings = {[image: string]: {[channel: string]: DestinationBinding}}

export function bindChannels(policy: Policy, sourceRepository: string): ChannelBindings {
  if (!isEcrRepositoryPath(sourceRepository)) throw new Error(`Invalid source build repository: ${sourceRepository}`)
  const destinations = new Set<string>()
  const sources = new Set<string>([sourceRepository, ...Object.keys(policy.images)])
  for (const [image, definition] of Object.entries(policy.images)) {
    for (const [name, channel] of Object.entries(definition.channels)) {
      const location = `images.${image}.channels.${name}`
      if (sources.has(channel.repository)) throw new Error(`${location}: destination conflicts with source build repository`)
      if (destinations.has(channel.repository)) throw new Error(`${location}: conflicting destination ${channel.repository}`)
      destinations.add(channel.repository)
    }
  }
  if (!Object.prototype.hasOwnProperty.call(policy.images, sourceRepository)) {
    throw new Error(`Unknown source build repository: ${sourceRepository}`)
  }
  const resolved: ChannelBindings = Object.create(null)
  const channels: {[channel: string]: DestinationBinding} = Object.create(null)
  for (const [name, channel] of Object.entries(policy.images[sourceRepository].channels)) {
    channels[name] = {repository: channel.repository}
  }
  resolved[sourceRepository] = channels
  return resolved
}

function canonical(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonical)
  if (value !== null && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical((value as Record<string, unknown>)[key])]))
  }
  return value
}

export function serializePolicy(entries: Paths): string {
  return JSON.stringify(canonical({paths: entries, version: 1}))
}

export function policyDigest(entries: Paths): string {
  return createHash('sha256').update(serializePolicy(entries), 'utf8').digest('hex')
}
