import { afterEach, beforeAll, beforeEach, describe, expect, it, type MockInstance, vi } from 'vitest'

import { MCP_EXEC_SKILLS_FEATURE_FLAG } from '@/hono/constants'
import { InstructionsBuilder } from '@/hono/instructions'
import type { ResolvedState } from '@/hono/request-state-resolver'
import { ToolCatalog } from '@/hono/tool-catalog'
import { ToolExecutor } from '@/hono/tool-executor'
import { getPostHogClient } from '@/lib/posthog'
import { PRODUCT_SERVED_SKILLS } from '@/skills/served-skills'
import { makeSkillFile, SkillCatalog } from '@/skills/skill-catalog'

import { makeToolExecutorState } from '../shared/test-utils'

// A fixture in place of the real list, so a change to a real skill's flag or consumers cannot break these cases.
const openSkill = 'open-skill'
const gatedSkill = 'gated-skill'
const gate = 'some-gate'
const scopedSkill = 'slack-skill'
const consumers = ['slack']

vi.mock('@/generated/served-skills.json', () => ({
    default: {
        skills: {
            'open-skill': { audience: 'customer' },
            'gated-skill': { audience: 'customer', feature_flag: 'some-gate' },
            'slack-skill': { audience: 'customer', consumers: ['slack'] },
        },
    },
}))

describe('ToolExecutor served skills', () => {
    let catalog: ToolCatalog
    let captureToolCall: MockInstance<ReturnType<typeof getPostHogClient>['captureToolCall']>

    beforeAll(async () => {
        catalog = new ToolCatalog()
        await catalog.warmup()
    })

    beforeEach(() => {
        captureToolCall = vi.spyOn(getPostHogClient(), 'captureToolCall').mockImplementation(() => {})
    })

    afterEach(() => {
        captureToolCall.mockRestore()
    })

    const misses = (): unknown[] =>
        captureToolCall.mock.calls
            .map(([call]) => call.properties ?? {})
            .filter((properties) => properties.$mcp_skill_lookup_miss_kind !== undefined)
            .map((properties) => [properties.$mcp_skill_lookup_miss_kind, properties.$mcp_skill_name])

    const unlistedSkill = 'internal-runbook'
    const skills = new SkillCatalog(
        [openSkill, gatedSkill, scopedSkill, unlistedSkill].map((name) => ({
            name,
            description: `The ${name} skill.`,
            files: [makeSkillFile('SKILL.md', `# ${name}`)],
        }))
    )
    const skillExecutor = (): ToolExecutor =>
        new ToolExecutor(catalog, new InstructionsBuilder(''), {
            getCatalog: () => skills.filter((name) => PRODUCT_SERVED_SKILLS.has(name)),
            getServedSkills: () => PRODUCT_SERVED_SKILLS,
            isInRelease: (name: string) => skills.has(name),
        } as any)
    const learn = async (
        command: string,
        state: ResolvedState
    ): Promise<{ content: { text: string }[]; isError?: boolean }> =>
        (await skillExecutor().handleToolCall({ name: 'exec', arguments: { command } }, state)) as any

    it.each([
        { label: 'a listed skill', skill: openSkill, served: true },
        { label: 'an unlisted skill', skill: unlistedSkill, served: false },
        { label: 'a gated skill without its flag', skill: gatedSkill, served: false },
        { label: 'a gated skill with its flag', skill: gatedSkill, gateOn: true, served: true },
        { label: 'a consumer skill to another caller', skill: scopedSkill, served: false },
        {
            label: 'a consumer skill to its consumer',
            skill: scopedSkill,
            consumer: consumers[0],
            served: true,
        },
    ])('learn serves $label: $served', async ({ skill, gateOn, consumer, served }) => {
        const state = makeToolExecutorState([], {
            useSingleExec: true,
            toolFeatureFlags: {
                [MCP_EXEC_SKILLS_FEATURE_FLAG]: true,
                ...(gateOn ? { [gate]: true } : {}),
            },
            ...(consumer
                ? {
                      sessionContext: {
                          mcpClientName: 'claude-ai',
                          mcpClientVersion: '1.0',
                          mcpProtocolVersion: '2025-03-26',
                          mcpConsumer: consumer,
                          mcpVendorClient: undefined,
                      },
                  }
                : {}),
        })

        const read = await learn(`learn posthog:${skill}`, state)
        const search = await learn(`learn -s "${skill}"`, state)

        expect(read.content[0]!.text.includes(`# ${skill}`)).toBe(served)
        expect(read.content[0]!.text.includes('Unknown skill')).toBe(!served)
        expect(search.content[0]!.text.includes(`posthog:${skill}`)).toBe(served)
        await vi.waitFor(() => expect(misses()).toEqual(served ? [] : [['not_served', skill]]))
    })

    it('records a skill that exists in no catalog as unknown, not as hidden', async () => {
        const state = makeToolExecutorState([], {
            useSingleExec: true,
            toolFeatureFlags: { [MCP_EXEC_SKILLS_FEATURE_FLAG]: true },
        })

        await learn('learn posthog:no-such-skill', state)

        await vi.waitFor(() => expect(misses()).toEqual([['unknown', 'no-such-skill']]))
    })
})
