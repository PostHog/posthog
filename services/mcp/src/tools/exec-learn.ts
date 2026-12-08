import { CODEX_TOOL_RESULT_TOKEN_LIMIT } from '@/lib/client-detection'
import { byteLength, maxResponseBytes } from '@/lib/response-budget'
import type { ProjectSkillCatalog, ProjectSkillList } from '@/skills/project-skill-catalog'
import {
    fitLearnOutput,
    formatLearnSearchResults,
    learnCommands,
    LearnLookupError,
    type LearnSearchResult,
    MAX_GLOBAL_SKILLS,
    type SkillCatalog,
} from '@/skills/skill-catalog'

export interface ExecLearnObserver {
    onGuidesDeferred?: (guideIds: string[]) => void
}

// Syntax line for the `learn` verb, appended to the command reference on hosts
// that receive a learn catalog. Shared with scripts/generate-exec-docs.ts so the
// published docs can't drift from the runtime declaration.
export const LEARN_COMMAND_LINE = 'learn <topic...> - load one or more learning topics\n'
export const LEARN_TOOL_NAME = 'learn'

/** The most built-in guide content one `learn` result carries. It sits below the smallest
 *  client tool-result limit, with room for the deferral notice and the exec response
 *  footers, so no client cuts a guide mid-text. */
export const LEARN_GUIDE_TOKEN_BUDGET = CODEX_TOOL_RESULT_TOKEN_LIMIT - 1_000

export interface ExecLearnGuide {
    id: string
    title: string
    description: string
    content: string
}

export type ExecLearnGuideSummary = Omit<ExecLearnGuide, 'content'>

/** A skill source is down or not configured — an operational condition, not an agent mistake. */
export class SkillsUnavailableError extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'SkillsUnavailableError'
    }
}

const SKILL_COMMAND_ARGUMENTS = [
    'skills',
    '-s "<up to 8 keywords>"',
    '-d <source>:<skill> [...]',
    'posthog:<skill> [path]',
    'project:<skill> [path]',
    '<source>:<skill> <path> [path...]',
    '<source>:<skill> [<source>:<skill>...]',
    '<source>:<skill> <path> -s "<up to 8 keywords>"',
    '<source>:<skill> <path> --lines <start>:<end>',
] as const

export function learnSkillCommands(command = 'learn'): string[] {
    return SKILL_COMMAND_ARGUMENTS.map((args) => `${command} ${args}`)
}
const MAX_SEARCH_QUERY_LENGTH = 200
const POSTHOG_SKILL_LIST_LIMIT = 300
// Bounds on batch fan-out to keep worst-case project-side API calls per command in check.
const MAX_DESCRIBE_SKILLS = 20
const MAX_BATCH_READS = 10
// Above this total, the zero-hit recovery links to `learn skills` instead of inlining every name.
const ZERO_HIT_INLINE_LIMIT = 25
export const QUALIFIED_IDENTIFIER = /^(posthog|project):/
// A path that itself starts with `posthog:`/`project:` parses as a multi-skill read, not a file read.
function skillReadUsage(command: string): string {
    return `Usage: ${command} <source>:<skill> [path...], ${command} <source>:<skill> <path> -s <query>, or ${command} <source>:<skill> <path> --lines <start>:<end>. Reads with several qualified names load several skills.`
}

type SkillSource = 'posthog' | 'project'

interface QualifiedSkill {
    source: SkillSource
    name: string
    identifier: string
    requestedAlias?: string
}

interface ExecLearnSkillSources {
    posthog: SkillCatalog | undefined
    project?: ProjectSkillCatalog
    projectUnavailableReason?: string
}

/** A successful skill content read — the consumption signal behind `llma skill invoked`. */
export interface SkillInvocation {
    source: SkillSource
    skill: string
    path?: string
    readKind: 'skill' | 'file' | 'file_search' | 'file_lines'
    /** The alias the caller typed when it resolved to `skill`, so unused aliases can be removed. */
    requestedAlias?: string
}

function invocationOf(
    skill: QualifiedSkill,
    path: string | undefined,
    readKind: SkillInvocation['readKind']
): SkillInvocation {
    return {
        source: skill.source,
        skill: skill.name,
        path,
        readKind,
        ...(skill.requestedAlias ? { requestedAlias: skill.requestedAlias } : {}),
    }
}

/** Combines small bundled guides with PostHog and current-project skills. */
export class ExecLearnCatalog {
    private readonly guidesById: Map<string, ExecLearnGuide>

    constructor(
        guides: readonly ExecLearnGuide[],
        private readonly skillSources?: ExecLearnSkillSources,
        private readonly onSkillInvoked?: (invocation: SkillInvocation) => void,
        private readonly onSkillMissed?: (skill: string) => void,
        private readonly command = 'learn'
    ) {
        this.guidesById = new Map()
        for (const guide of guides) {
            if (guide.id === 'skills' || guide.id.startsWith('-')) {
                throw new Error(`Reserved exec learn guide ID: "${guide.id}"`)
            }
            if (this.guidesById.has(guide.id)) {
                throw new Error(`Duplicate exec learn guide ID: "${guide.id}"`)
            }
            this.guidesById.set(guide.id, guide)
        }
    }

    async execute(input: string, observer: ExecLearnObserver = {}): Promise<string> {
        const rest = input.trim()
        if (!rest) {
            const result: Record<string, unknown> = {
                guides: this.listGuides(),
            }
            if (this.skillSources) {
                result.skills = {
                    posthogAvailable: this.skillSources.posthog !== undefined,
                    projectAvailable: this.skillSources.project !== undefined,
                    commands: learnSkillCommands(this.command),
                }
            }
            return JSON.stringify(result)
        }

        const tokens = tokenizeLearnInput(rest)
        const isSkillRequest =
            tokens[0] === 'skills' || tokens[0] === '-s' || tokens[0] === '-d' || tokens[0]!.includes(':')
        if (!this.skillSources && isSkillRequest) {
            return JSON.stringify({
                available: false,
                reason: 'Skill discovery is not enabled for this connection.',
            })
        }

        if (tokens.length === 1 && tokens[0] === 'skills') {
            return await this.listSkills()
        }

        if (tokens[0] === '-s') {
            const query = tokens.slice(1).join(' ')
            this.validateSearchQuery(query, `${this.command} -s "<task keywords>"`)
            return await this.searchSkills(query)
        }

        if (tokens[0] === '-d') {
            return await this.describeSkills(tokens.slice(1))
        }

        if (!tokens[0]!.includes(':')) {
            return this.readGuides(tokens, observer)
        }

        // Every token a qualified identifier → read several skills in one command.
        if (tokens.length > 1 && tokens.every((token) => QUALIFIED_IDENTIFIER.test(token))) {
            return await this.batchReadSkills(tokens)
        }

        const [identifier, ...args] = tokens
        const skill = this.canonicalSkill(parseQualifiedSkill(identifier!, this.command))
        if (args.length === 0) {
            return await this.readSkill(skill)
        }
        const flagIndex = args.findIndex((token) => token === '-s' || token === '--lines')
        const paths = flagIndex === -1 ? args : args.slice(0, flagIndex)
        if (paths.includes('--file')) {
            throw new Error(
                `\`${this.command}\` does not support --file. Pass the file path directly: \`${this.command} <source>:<skill> <path>\`.`
            )
        }

        if (flagIndex === -1) {
            if (args.length === 1) {
                return await this.readSkill(skill, args[0])
            }
            return await this.batchReadFiles(skill, args)
        }

        if (paths.length !== 1) {
            throw new Error(skillReadUsage(this.command))
        }
        const path = paths[0]!
        const flag = args[flagIndex]
        const flagArgs = args.slice(flagIndex + 1)
        if (flag === '-s') {
            const query = flagArgs.join(' ')
            this.validateSearchQuery(query, `${this.command} <source>:<skill> <path> -s "<keywords>"`)
            return await this.searchSkillFile(skill, path, query)
        }
        if (flag === '--lines' && flagArgs.length === 1) {
            const range = flagArgs[0]!.match(/^(\d+):(\d+)$/)
            if (!range) {
                throw new Error(`Usage: ${this.command} <source>:<skill> <path> --lines <start>:<end>`)
            }
            return await this.readSkillLines(skill, path, Number(range[1]), Number(range[2]))
        }
        throw new Error(skillReadUsage(this.command))
    }

    private async batchReadSkills(identifiers: string[]): Promise<string> {
        if (identifiers.length > MAX_BATCH_READS) {
            throw new Error(`${this.command} reads at most ${MAX_BATCH_READS} skills at once. Split the batch.`)
        }
        const skills = identifiers.map((identifier) =>
            this.canonicalSkill(parseQualifiedSkill(identifier, this.command))
        )
        // Fetch all before reporting any: a mid-batch failure rejects the whole
        // command, so no already-read sibling should fire an invocation.
        const reads = await Promise.all(skills.map((skill) => this.readSkillContent(skill)))
        const { text, included } = joinWithinLearnBudget(
            reads.map((read, index) => ({ ...read, name: identifiers[index]! })),
            (read) => read.content,
            (names) => `learn ${names.join(' ')}`
        )
        for (const read of included) {
            this.reportInvocation(read.invocation)
        }
        return fitLearnOutput(text)
    }

    private async batchReadFiles(skill: QualifiedSkill, paths: string[]): Promise<string> {
        if (paths.length > MAX_BATCH_READS) {
            throw new Error(`${this.command} reads at most ${MAX_BATCH_READS} files at once. Split the batch.`)
        }
        // See batchReadSkills: report only after every read resolves.
        const reads = await Promise.all(paths.map((path) => this.readSkillContent(skill, path)))
        const { text, included } = joinWithinLearnBudget(
            reads.map((read, index) => ({ ...read, name: paths[index]! })),
            (read) => read.content,
            (names) => `learn ${skill.source}:${skill.name} ${names.join(' ')}`
        )
        for (const read of included) {
            this.reportInvocation(read.invocation)
        }
        return fitLearnOutput(text)
    }

    private async describeSkills(identifiers: string[]): Promise<string> {
        if (identifiers.length === 0) {
            throw new Error(`Usage: ${this.command} -d <source>:<skill> [<source>:<skill>...]`)
        }
        if (identifiers.length > MAX_DESCRIBE_SKILLS) {
            throw new Error(
                `${this.command} -d describes at most ${MAX_DESCRIBE_SKILLS} skills at once. Split the batch.`
            )
        }

        const parsed = identifiers.map((identifier) => ({ identifier, skill: tryParseQualifiedSkill(identifier) }))
        let projectDescriptions: Map<string, string> | undefined
        let projectUnavailable: string | undefined
        const projectNames = parsed.filter(({ skill }) => skill?.source === 'project').map(({ skill }) => skill!.name)
        if (projectNames.length > 0) {
            if (!this.skillSources?.project) {
                projectUnavailable = this.requireProjectUnavailableReason()
            } else {
                try {
                    // Resolves names past a truncated listing via the exact-name endpoint, so a real
                    // skill beyond the list cap isn't misreported as unknown.
                    projectDescriptions = await this.skillSources.project.describe(projectNames)
                } catch (error) {
                    projectUnavailable = formatProjectError(error)
                }
            }
        }

        const lines = parsed.map(({ identifier, skill }) => {
            if (!skill) {
                return `[unknown skill: ${identifier}]`
            }
            if (skill.source === 'posthog') {
                if (!this.skillSources?.posthog) {
                    return '[posthog skills unavailable: PostHog skills are temporarily unavailable.]'
                }
                const name = this.skillSources.posthog.resolve(skill.name)
                return name !== undefined
                    ? `posthog:${name}: ${this.skillSources.posthog.describe(name)}`
                    : `[unknown skill: ${identifier}]`
            }
            if (projectUnavailable !== undefined) {
                return `[project skills unavailable: ${projectUnavailable}]`
            }
            const description = projectDescriptions?.get(skill.name)
            return description !== undefined
                ? `project:${skill.name}: ${description}`
                : `[unknown skill: ${identifier}]`
        })
        return fitLearnOutput(lines.join('\n'))
    }

    private async listSkills(): Promise<string> {
        const allPosthogNames = this.skillSources?.posthog?.listNames() ?? []
        const posthogNames = allPosthogNames.slice(0, POSTHOG_SKILL_LIST_LIMIT).map((name) => `posthog:${name}`)
        let project:
            | { available: true; count: number; listed: number; truncated: boolean; skills: string[] }
            | { available: false; reason: string }

        if (!this.skillSources?.project) {
            project = { available: false, reason: this.requireProjectUnavailableReason() }
        } else {
            try {
                const result = await this.skillSources.project.listNames()
                project = {
                    available: true,
                    count: result.count,
                    listed: result.names.length,
                    truncated: result.truncated,
                    skills: result.names.map((name) => `project:${name}`),
                }
            } catch (error) {
                project = { available: false, reason: formatProjectError(error) }
            }
        }

        return fitLearnOutput(
            JSON.stringify({
                posthog: {
                    available: this.skillSources?.posthog !== undefined,
                    count: allPosthogNames.length,
                    listed: posthogNames.length,
                    truncated: posthogNames.length < allPosthogNames.length,
                    skills: posthogNames,
                },
                project,
            })
        )
    }

    private async searchSkills(query: string): Promise<string> {
        const results: LearnSearchResult[] = this.skillSources?.posthog?.searchResults(query, 'posthog:') ?? []
        const warnings: string[] = []
        if (!this.skillSources?.posthog) {
            warnings.push('PostHog skills are temporarily unavailable.')
        }

        if (!this.skillSources?.project) {
            warnings.push(`Project skills unavailable: ${this.requireProjectUnavailableReason()}`)
        } else {
            try {
                results.push(...(await this.skillSources.project.searchResults(query)))
            } catch (error) {
                warnings.push(`Project skills unavailable: ${formatProjectError(error)}`)
            }
        }

        // Merge both sources by relevance so an exact project match can outrank a weak PostHog one.
        const merged = results
            .sort(
                (left, right) =>
                    (right.score ?? 0) - (left.score ?? 0) || left.identifier.localeCompare(right.identifier)
            )
            .slice(0, MAX_GLOBAL_SKILLS)
        const sections = merged.length > 0 ? formatLearnSearchResults(merged) : await this.zeroHitRecovery(query)
        return fitLearnOutput(
            warnings.length > 0 ? `${sections}\n\n${warnings.map((warning) => `[${warning}]`).join('\n')}` : sections
        )
    }

    private async zeroHitRecovery(query: string): Promise<string> {
        const projectSearched = this.skillSources?.project !== undefined
        const header =
            `No skills matched "${query}".\n` +
            (projectSearched
                ? 'None of the query words appear in any skill.'
                : 'None of the query words appear in any PostHog skill; project skills were not searched.') +
            ' Try fewer or broader keywords (single words match best).'

        const posthogNames = this.skillSources?.posthog?.listNames() ?? []
        let projectListing: ProjectSkillList | undefined
        if (this.skillSources?.project) {
            try {
                projectListing = await this.skillSources.project.listNames()
            } catch {
                // Fall through to the link form; the search-level warning already explains the failure.
            }
        }

        const projectCount = projectSearched ? projectListing?.count : 0
        if (projectCount !== undefined && posthogNames.length + projectCount <= ZERO_HIT_INLINE_LIMIT) {
            const lines = [header, '', 'Available skills:']
            if (posthogNames.length > 0) {
                lines.push(`posthog: ${posthogNames.join(', ')}`)
            }
            if (projectListing && projectListing.names.length > 0) {
                lines.push(`project: ${projectListing.names.join(', ')}`)
            }
            return lines.join('\n')
        }

        // An unset listing means the count is unknown (transient failure), not zero —
        // claiming "0 project skills" would send the agent down the no-skill path.
        const counts = projectListing
            ? `${posthogNames.length} posthog and ${projectListing.count} project skills exist`
            : projectSearched
              ? `${posthogNames.length} posthog skills exist; the project skill listing is temporarily unavailable`
              : `${posthogNames.length} posthog skills exist; project skills were not searched`
        return (
            `${header}\n\n` +
            `${counts} — ` +
            `run \`${this.command} skills\` to list names, or \`${this.command} -d <source>:<skill>\` to describe specific ones.`
        )
    }

    private async readSkill(skill: QualifiedSkill, path?: string): Promise<string> {
        const { content, invocation } = await this.readSkillContent(skill, path)
        this.reportInvocation(invocation)
        return content
    }

    /** Fetches skill content and builds its invocation signal without reporting it —
     *  batch reads report only after every sibling read resolves, so a mid-batch
     *  failure can't over-report the reads that already succeeded. */
    private async readSkillContent(
        skill: QualifiedSkill,
        path?: string
    ): Promise<{ content: string; invocation: SkillInvocation }> {
        const content =
            skill.source === 'posthog'
                ? this.readPostHogSkill(skill.name, (skills) =>
                      skills.read(skill.name, path, skill.identifier, learnCommands(this.command))
                  )
                : await this.requireProjectSkills().read(skill.name, path)
        return {
            content,
            invocation: invocationOf(skill, path, path ? 'file' : 'skill'),
        }
    }

    private async searchSkillFile(skill: QualifiedSkill, path: string, query: string): Promise<string> {
        const content =
            skill.source === 'posthog'
                ? this.readPostHogSkill(skill.name, (skills) =>
                      skills.searchFile(skill.name, path, query, skill.identifier, learnCommands(this.command))
                  )
                : await this.requireProjectSkills().searchFile(skill.name, path, query)
        this.reportInvocation(invocationOf(skill, path, 'file_search'))
        return content
    }

    private async readSkillLines(skill: QualifiedSkill, path: string, start: number, end: number): Promise<string> {
        const content =
            skill.source === 'posthog'
                ? this.readPostHogSkill(skill.name, (skills) =>
                      skills.readLines(skill.name, path, start, end, skill.identifier, learnCommands(this.command))
                  )
                : await this.requireProjectSkills().readLines(skill.name, path, start, end)
        this.reportInvocation(invocationOf(skill, path, 'file_lines'))
        return content
    }

    /** Fires only after a successful read; a listener failure never breaks `learn`. */
    private reportInvocation(invocation: SkillInvocation): void {
        try {
            this.onSkillInvoked?.(invocation)
        } catch {
            // analytics must never break skill delivery
        }
    }

    private canonicalSkill(skill: QualifiedSkill): QualifiedSkill {
        const name = skill.source === 'posthog' ? this.skillSources?.posthog?.resolve(skill.name) : undefined
        return name === undefined || name === skill.name
            ? skill
            : { ...skill, name, identifier: `posthog:${name}`, requestedAlias: skill.name }
    }

    private readPostHogSkill<T>(name: string, read: (skills: SkillCatalog) => T): T {
        const skills = this.requirePostHogSkills()
        try {
            return read(skills)
        } catch (error) {
            if (error instanceof LearnLookupError && error.code === 'unknown_skill') {
                try {
                    this.onSkillMissed?.(name)
                } catch {
                    // analytics must never break skill delivery
                }
            }
            throw error
        }
    }

    private validateSearchQuery(query: string, usage: string): void {
        if (!query.trim()) {
            throw new Error(`Search query cannot be empty. Usage: ${usage}.`)
        }
        if (query.length > MAX_SEARCH_QUERY_LENGTH) {
            throw new Error(`Search query must be at most ${MAX_SEARCH_QUERY_LENGTH} characters.`)
        }
    }

    private listGuides(): ExecLearnGuideSummary[] {
        return [...this.guidesById.values()].map(({ content: _content, ...summary }) => summary)
    }

    private readGuides(guideIds: string[], observer: ExecLearnObserver): string {
        const uniqueGuideIds = [...new Set(guideIds)]
        const guides = uniqueGuideIds.map((guideId) => this.guidesById.get(guideId))
        const unknownGuideIds = uniqueGuideIds.filter((_, index) => guides[index] === undefined)
        if (unknownGuideIds.length > 0) {
            const available = this.listGuides()
                .map((guide) => guide.id)
                .join(', ')
            const unknown = unknownGuideIds.map((guideId) => `"${guideId}"`).join(', ')
            const availableHint = available ? ` Available: ${available}.` : ''
            const command = this.command
            const recovery = this.skillSources
                ? ` To load a skill, run \`${command} -s "<task keywords>"\`, then \`${command} posthog:<skill>\` or \`${command} project:<skill>\` using the exact qualified name from the results.`
                : ` Run \`${command}\` to list available topics.`
            throw new LearnLookupError(
                'unknown_topic',
                `Unknown learning ${unknownGuideIds.length === 1 ? 'topic' : 'topics'}: ${unknown}.${availableHint}${recovery}`
            )
        }

        const resolvedGuides = guides.filter((guide) => guide !== undefined)
        if (resolvedGuides.length === 1) {
            return resolvedGuides[0]!.content
        }

        const { text, included } = joinWithinLearnBudget(
            resolvedGuides.map((guide) => ({ ...guide, name: guide.id })),
            (guide) => `## ${guide.title}\n\n${guide.content}`,
            (names) => `learn ${names.join(' ')}`
        )
        const deferred = resolvedGuides
            .map((guide) => guide.id)
            .filter((guideId) => !included.some((guide) => guide.id === guideId))
        if (deferred.length > 0) {
            observer.onGuidesDeferred?.(deferred)
        }
        return text
    }

    private requirePostHogSkills(): SkillCatalog {
        if (!this.skillSources?.posthog) {
            throw new SkillsUnavailableError(
                'PostHog skills are temporarily unavailable. Core exec commands are still available.'
            )
        }
        return this.skillSources.posthog
    }

    private requireProjectSkills(): ProjectSkillCatalog {
        if (!this.skillSources?.project) {
            throw new SkillsUnavailableError(this.requireProjectUnavailableReason())
        }
        return this.skillSources.project
    }

    private requireProjectUnavailableReason(): string {
        return this.skillSources?.projectUnavailableReason ?? 'Project skills are temporarily unavailable.'
    }
}

/**
 * Whole items that fit load now and the rest are named for a later call, so a client limit never
 * cuts one in the middle. The first item always loads, even when it alone exceeds the budget.
 */
function joinWithinLearnBudget<T extends { name: string }>(
    items: T[],
    render: (item: T) => string,
    retryCommand: (names: string[]) => string
): { text: string; included: T[] } {
    const maxBytes = maxResponseBytes(LEARN_GUIDE_TOKEN_BUDGET)
    const sections: string[] = []
    const included: T[] = []
    const deferred: string[] = []
    let bytes = 0
    for (const item of items) {
        const section = render(item)
        const cost = byteLength(section) + (sections.length > 0 ? 2 : 0)
        if (sections.length > 0 && bytes + cost > maxBytes) {
            deferred.push(item.name)
            continue
        }
        sections.push(section)
        included.push(item)
        bytes += cost
    }
    if (deferred.length > 0) {
        sections.push(
            `[Not loaded, so that this result fits in one tool response: ${deferred.join(', ')}. Run \`${retryCommand(deferred)}\` in a separate command.]`
        )
    }
    return { text: sections.join('\n\n'), included }
}

function parseQualifiedSkill(identifier: string, command: string): QualifiedSkill {
    const skill = tryParseQualifiedSkill(identifier)
    if (!skill) {
        throw new LearnLookupError(
            'unknown_topic',
            `Unknown guide or unqualified skill: "${identifier}". Use \`${command} posthog:<skill>\` or \`${command} project:<skill>\`.`
        )
    }
    if (skill.name.includes('/')) {
        throw new Error(
            `Invalid skill identifier: "${identifier}". Separate the skill name and file path with a space: \`${command} <source>:<skill> <path>\`.`
        )
    }
    return skill
}

function tryParseQualifiedSkill(identifier: string): QualifiedSkill | undefined {
    const match = identifier.match(/^(posthog|project):(.+)$/)
    if (!match?.[1] || !match[2]) {
        return undefined
    }
    return { source: match[1] as SkillSource, name: match[2], identifier }
}

export function tokenizeLearnInput(input: string): string[] {
    const tokens: string[] = []
    let token = ''
    let quote: '"' | "'" | undefined
    let escaping = false

    for (const character of input) {
        if (escaping) {
            token += character
            escaping = false
        } else if (character === '\\' && quote) {
            escaping = true
        } else if (quote) {
            if (character === quote) {
                quote = undefined
            } else {
                token += character
            }
        } else if (character === '"' || character === "'") {
            quote = character
        } else if (/\s/.test(character)) {
            if (token) {
                tokens.push(token)
                token = ''
            }
        } else {
            token += character
        }
    }

    if (quote) {
        throw new Error('Unterminated quote in learn command.')
    }
    if (escaping) {
        token += '\\'
    }
    if (token) {
        tokens.push(token)
    }
    return tokens
}

function formatProjectError(error: unknown): string {
    return error instanceof Error ? error.message.slice(0, 500) : 'Project skill request failed.'
}
