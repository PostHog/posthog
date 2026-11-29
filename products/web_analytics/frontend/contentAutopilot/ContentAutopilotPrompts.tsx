import { useActions, useValues } from 'kea'

import {
    Button,
    Checkbox,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    DropdownMenuSeparator,
    FilterClearItem,
    FilterMenuTrigger,
    FilterRadioSubMenu,
    FilterSubMenu,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import type { AEOPromptApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { AiVisibilityBanner } from './AiVisibilityBanner'
import { AiVisibilityCard } from './AiVisibilityCard'
import { AI_VISIBILITY_TAB_FILTERS } from './aiVisibilityFilters'
import { AiVisibilityLabelledChip } from './AiVisibilityLabelledChip'
import { AiVisibilityTable } from './AiVisibilityTable'
import { AiVisibilityTag } from './AiVisibilityTag'
import { aiVisibilityTopicsLogic } from './aiVisibilityTopicsLogic'
import { ContentAutopilotCheckResult } from './ContentAutopilotCheckResult'
import { ContentAutopilotEngineLabel } from './ContentAutopilotEngineLabel'
import { ContentAutopilotFavicon } from './ContentAutopilotFavicon'
import { ContentAutopilotFilterBar } from './ContentAutopilotFilterBar'
import { contentAutopilotFiltersLogic } from './contentAutopilotFiltersLogic'
import { contentAutopilotLogic } from './contentAutopilotLogic'
import { ContentAutopilotMentionResultTag } from './ContentAutopilotMentionResultTag'
import { ContentAutopilotPromptActiveSwitch } from './ContentAutopilotPromptActiveSwitch'
import { ContentAutopilotPromptBrands } from './ContentAutopilotPromptBrands'
import { ContentAutopilotPromptsDisabled } from './ContentAutopilotPromptsDisabled'
import { PROMPTS_PAGE_SIZE, type PromptCoverage, contentAutopilotPromptsLogic } from './contentAutopilotPromptsLogic'
import { ContentAutopilotPromptsSelectionBar } from './ContentAutopilotPromptsSelectionBar'
import { ContentAutopilotPromptsSetTopicDialog } from './ContentAutopilotPromptsSetTopicDialog'
import { ContentAutopilotPromptSuggestButton } from './ContentAutopilotPromptSuggestButton'
import { ContentAutopilotRateBar } from './ContentAutopilotRateBar'
import { engineLabel, isNoSearchEngine, promptSearches } from './utils'

const MutedCell = ({ children }: { children: React.ReactNode }): JSX.Element => (
    <Text size="xs" variant="muted" render={<span className="whitespace-nowrap" />}>
        {children}
    </Text>
)

const checkTag = (prompt: AEOPromptApi, engine: string): JSX.Element => {
    const check = prompt.latest_checks.find((latest) => latest.engine === engine)
    if (!check) {
        return <MutedCell>-</MutedCell>
    }
    if (check.mode === 'no_search') {
        return <ContentAutopilotMentionResultTag mentioned={check.mentioned} checkFailed={check.check_failed} />
    }
    return (
        <ContentAutopilotCheckResult
            cited={check.cited}
            checkFailed={check.check_failed}
            position={check.target_best_position}
        />
    )
}

const PromptSearchesLine = ({ prompt }: { prompt: AEOPromptApi }): JSX.Element | null => {
    const { primary, byEngine, distinct } = promptSearches(prompt)
    if (!primary) {
        return null
    }
    return (
        <Tooltip>
            <TooltipTrigger
                render={
                    <Text
                        size="xs"
                        variant="muted"
                        render={<div className="m-0 mt-0.5 max-w-120 truncate" />}
                        tabIndex={0}
                        data-attr="content-autopilot-prompt-searches"
                    />
                }
            >
                Searched for "{primary}"{distinct > 1 ? ` +${distinct - 1} more` : ''}
            </TooltipTrigger>
            <TooltipContent className="max-w-80">
                <div className="flex flex-col gap-1">
                    {byEngine.map(({ engine, queries }) => (
                        <div key={engine}>
                            <div className="font-semibold">{engineLabel(engine)} searched</div>
                            {queries.map((query) => (
                                <div key={query}>{query}</div>
                            ))}
                        </div>
                    ))}
                </div>
            </TooltipContent>
        </Tooltip>
    )
}

const LOADING_ROWS = 6

const SelectPageCheckbox = (): JSX.Element => {
    const { selectablePromptIds, selectedPromptIds, promptsLoading } = useValues(contentAutopilotPromptsLogic)
    const { selectPrompts, clearPromptSelection } = useActions(contentAutopilotPromptsLogic)
    const all = selectablePromptIds.length > 0 && selectedPromptIds.length === selectablePromptIds.length
    return (
        <Checkbox
            size="sm"
            checked={all}
            indeterminate={!all && selectedPromptIds.length > 0}
            onCheckedChange={(checked) => (checked ? selectPrompts(selectablePromptIds) : clearPromptSelection())}
            disabledReason={
                promptsLoading
                    ? 'Wait for the prompts to load'
                    : selectablePromptIds.length === 0
                      ? 'No prompts on this page can be changed'
                      : undefined
            }
            aria-label="Select every prompt on this page"
            data-attr="content-autopilot-prompts-select-page"
        />
    )
}

const SelectPromptCheckbox = ({ prompt }: { prompt: AEOPromptApi }): JSX.Element => {
    const { selectedPromptIds, promptsLoading } = useValues(contentAutopilotPromptsLogic)
    const { togglePromptSelected } = useActions(contentAutopilotPromptsLogic)
    return (
        <Checkbox
            size="sm"
            checked={selectedPromptIds.includes(prompt.id)}
            onCheckedChange={() => togglePromptSelected(prompt.id)}
            disabledReason={
                promptsLoading
                    ? 'Wait for the prompts to load'
                    : prompt.archived_at
                      ? 'Restore the prompt to change it'
                      : undefined
            }
            aria-label={`Select ${prompt.prompt}`}
            data-attr="content-autopilot-prompt-select"
        />
    )
}

const PromptLimitChip = (): JSX.Element | null => {
    const { setupContext } = useValues(contentAutopilotPromptsLogic)
    if (!setupContext) {
        return null
    }
    return (
        <Tooltip>
            <TooltipTrigger
                render={<span className="whitespace-nowrap tabular-nums" />}
                tabIndex={0}
                data-attr="content-autopilot-prompt-limit"
            >
                <AiVisibilityLabelledChip label="Prompt limit">
                    <span translate="no">{`${setupContext.active_prompts} / ${setupContext.max_active_prompts}`}</span>
                </AiVisibilityLabelledChip>
            </TooltipTrigger>
            <TooltipContent className="max-w-80">
                {`While AI visibility is in alpha, a project can have up to ${setupContext.max_active_prompts} active prompts. Each one is checked by every enabled engine on its schedule.`}
            </TooltipContent>
        </Tooltip>
    )
}

type PromptsView = 'all' | 'needs-improvement'

const ALL = 'all'

const COVERAGE_OPTIONS: { value: PromptCoverage | typeof ALL; label: string }[] = [
    { value: ALL, label: 'All prompts' },
    { value: 'gap', label: 'Gaps: a competitor, not you' },
    { value: 'shared', label: 'You and a competitor' },
    { value: 'own_only', label: 'Only you' },
    { value: 'neither', label: 'No tracked brand' },
]

/** The list's own filters. The date, engine, topic and branded filters sit in the shared filter bar beside it. */
const PromptsFilterMenu = (): JSX.Element => {
    const { needsImprovement, showArchived, coverage, brandFilter, brandOptions, excludeOwnBrand } =
        useValues(contentAutopilotPromptsLogic)
    const { setNeedsImprovement, setShowArchived, setCoverage, setBrandFilter, setExcludeOwnBrand, loadBrandRankings } =
        useActions(contentAutopilotPromptsLogic)
    const view: PromptsView = needsImprovement ? 'needs-improvement' : 'all'
    const active = needsImprovement || showArchived || coverage !== null || brandFilter !== null || excludeOwnBrand

    return (
        <DropdownMenu onOpenChange={(open) => open && loadBrandRankings()}>
            <FilterMenuTrigger active={active} dataAttr="content-autopilot-prompts-filter" />
            <DropdownMenuContent align="start" className="min-w-64">
                <FilterSubMenu
                    label="Show"
                    value={needsImprovement ? 'Needs improvement' : 'All prompts'}
                    active={needsImprovement}
                    dataAttr="content-autopilot-prompts-needs-improvement"
                >
                    <DropdownMenuRadioGroup
                        value={view}
                        onValueChange={(next) => setNeedsImprovement((next as PromptsView) === 'needs-improvement')}
                    >
                        <DropdownMenuRadioItem value="all">All prompts</DropdownMenuRadioItem>
                        <DropdownMenuRadioItem
                            value="needs-improvement"
                            tooltip="Prompts the AI assistants answered in the chosen date range without citing your site."
                        >
                            Needs improvement
                        </DropdownMenuRadioItem>
                    </DropdownMenuRadioGroup>
                </FilterSubMenu>
                <FilterRadioSubMenu
                    label="Coverage"
                    options={COVERAGE_OPTIONS}
                    value={coverage ?? ALL}
                    defaultValue={ALL}
                    onChange={(next) => setCoverage(next === ALL ? null : next)}
                    dataAttr="content-autopilot-prompts-coverage"
                    optionDataAttr="content-autopilot-prompts-coverage-option"
                />
                <FilterRadioSubMenu
                    label="Brand"
                    options={[
                        { value: ALL, label: 'Any brand' },
                        ...brandOptions.map((option) => ({
                            value: option.domain,
                            label: option.isOwn ? `${option.name} (you)` : option.name,
                            icon: <ContentAutopilotFavicon domain={option.domain} />,
                        })),
                    ]}
                    value={brandFilter ?? ALL}
                    defaultValue={ALL}
                    onChange={(next) => setBrandFilter(next === ALL ? null : next)}
                    dataAttr="content-autopilot-prompts-brand"
                    optionDataAttr="content-autopilot-prompts-brand-option"
                />
                <DropdownMenuSeparator />
                <DropdownMenuCheckboxItem
                    checked={excludeOwnBrand}
                    closeOnClick={false}
                    onCheckedChange={(checked) => setExcludeOwnBrand(checked)}
                    data-attr="content-autopilot-prompts-exclude-own-brand"
                >
                    Exclude own brand
                </DropdownMenuCheckboxItem>
                <DropdownMenuCheckboxItem
                    checked={showArchived}
                    closeOnClick={false}
                    onCheckedChange={(checked) => setShowArchived(checked)}
                    data-attr="content-autopilot-prompts-show-archived"
                >
                    Show archived
                </DropdownMenuCheckboxItem>
                <FilterClearItem
                    active={active}
                    onClear={() => {
                        if (needsImprovement) {
                            setNeedsImprovement(false)
                        }
                        if (showArchived) {
                            setShowArchived(false)
                        }
                        if (coverage !== null) {
                            setCoverage(null)
                        }
                        if (brandFilter !== null) {
                            setBrandFilter(null)
                        }
                        if (excludeOwnBrand) {
                            setExcludeOwnBrand(false)
                        }
                    }}
                    dataAttr="content-autopilot-prompts-filters-clear"
                />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}

export const ContentAutopilotPrompts = (): JSX.Element => {
    const {
        prompts,
        promptsLoading,
        promptsError,
        promptsPage,
        promptEngines,
        showArchived,
        needsImprovement,
        coverage,
        brandFilter,
        excludeOwnBrand,
        tracksCompetitors,
    } = useValues(contentAutopilotPromptsLogic)
    const { loadAeoPrompts, setNeedsImprovement, setPromptsPage, setShowArchived, setCoverage, setBrandFilter } =
        useActions(contentAutopilotPromptsLogic)
    // The topic list counts every prompt that is not archived, so an empty one means the project has no prompts yet.
    const { promptTopics, promptTopicsError } = useValues(aiVisibilityTopicsLogic)
    const { filters } = useValues(contentAutopilotFiltersLogic)
    const { setTopic } = useActions(contentAutopilotFiltersLogic)
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)

    if (promptsError === 'forbidden') {
        return <ContentAutopilotPromptsDisabled />
    }

    const count = prompts?.count ?? 0
    const firstRun = prompts !== null && count === 0 && !showArchived && promptTopics?.length === 0
    // With no prompts on the page, the topics decide between the first-run state and no matches, so wait for them.
    const waitingForTopics = prompts !== null && count === 0 && promptTopics === null && !promptTopicsError
    const narrowed =
        needsImprovement || showArchived || filters.topic !== null || coverage !== null || brandFilter !== null
    const clearFilters = (): void => {
        if (coverage !== null) {
            setCoverage(null)
        }
        if (brandFilter !== null) {
            setBrandFilter(null)
        }
        if (needsImprovement) {
            setNeedsImprovement(false)
        }
        if (showArchived) {
            setShowArchived(false)
        }
        if (filters.topic !== null) {
            setTopic(null, 'prompts')
        }
    }

    return (
        <section className="flex flex-col gap-3">
            <div className="flex flex-wrap items-center gap-2">
                <ContentAutopilotFilterBar
                    tab="prompts"
                    filters={AI_VISIBILITY_TAB_FILTERS.prompts}
                    showFreshness={false}
                />
                <PromptsFilterMenu />
            </div>
            <ContentAutopilotPromptsSelectionBar />
            <ContentAutopilotPromptsSetTopicDialog />

            {promptsError === 'failed' ? (
                <AiVisibilityBanner
                    type="error"
                    action={{ children: 'Try again', onClick: loadAeoPrompts, loading: promptsLoading }}
                >
                    Couldn't load prompts. Try again, and if it keeps happening contact support.
                </AiVisibilityBanner>
            ) : null}

            {prompts === null && promptsError ? null : firstRun ? (
                <Empty className="rounded-md border p-6">
                    <EmptyHeader className="max-w-xl">
                        <EmptyTitle>No prompts yet</EmptyTitle>
                        <EmptyDescription>
                            Add the questions your buyers ask AI assistants. PostHog can suggest them from your site, or
                            you can write your own. You can also import prompts with the API (
                            <code>POST /api/projects/:project_id/aeo_prompts/bulk_import/</code>) or the PostHog MCP
                            tools.
                        </EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <ContentAutopilotPromptSuggestButton type="primary" />
                    </EmptyContent>
                </Empty>
            ) : (
                <AiVisibilityCard
                    title="Prompts"
                    description="PostHog sends each active prompt to AI assistants on each engine's schedule and records whether the answer cites your site. Open a prompt to see the answers, edit it, or archive it."
                    actions={<PromptLimitChip />}
                >
                    <AiVisibilityTable
                        size="small"
                        dataSource={prompts?.results ?? []}
                        rowKey="id"
                        // Before the first page arrives, placeholder rows hold the table's shape.
                        loading={promptsLoading || prompts === null || waitingForTopics}
                        loadingSkeletonRows={LOADING_ROWS}
                        emptyState={
                            <Empty>
                                <EmptyHeader>
                                    <EmptyTitle>
                                        {needsImprovement
                                            ? 'No prompts need improvement'
                                            : coverage === 'gap' && tracksCompetitors === false
                                              ? 'Add competitors to see gaps'
                                              : coverage === 'gap'
                                                ? 'No prompt names a competitor without you in this range'
                                                : 'No prompts match these filters'}
                                    </EmptyTitle>
                                    {needsImprovement ? (
                                        <EmptyDescription>
                                            A prompt shows here when an AI assistant answered it in the selected date
                                            range without citing your site.
                                        </EmptyDescription>
                                    ) : coverage === 'gap' && tracksCompetitors === false ? (
                                        <EmptyDescription>
                                            A gap is a prompt whose answers name a competitor and never you. Confirm the
                                            competitors to track in settings.
                                        </EmptyDescription>
                                    ) : null}
                                </EmptyHeader>
                                {coverage === 'gap' && tracksCompetitors === false ? (
                                    <EmptyContent>
                                        <Button
                                            variant="outline"
                                            onClick={() => setWorkspaceTab('settings')}
                                            data-attr="content-autopilot-prompts-gaps-add-competitors"
                                        >
                                            Open settings
                                        </Button>
                                    </EmptyContent>
                                ) : narrowed ? (
                                    <EmptyContent>
                                        <Button
                                            variant="outline"
                                            onClick={clearFilters}
                                            data-attr="content-autopilot-prompts-empty-clear-filters"
                                        >
                                            Clear filters
                                        </Button>
                                    </EmptyContent>
                                ) : null}
                            </Empty>
                        }
                        pagination={{
                            controlled: true,
                            pageSize: PROMPTS_PAGE_SIZE,
                            currentPage: promptsPage,
                            entryCount: count,
                            onForward:
                                promptsPage * PROMPTS_PAGE_SIZE < count
                                    ? () => setPromptsPage(promptsPage + 1)
                                    : undefined,
                            onBackward: promptsPage > 1 ? () => setPromptsPage(promptsPage - 1) : undefined,
                        }}
                        columns={[
                            {
                                title: <SelectPageCheckbox />,
                                key: 'select',
                                className: 'w-0',
                                render: (_, prompt) => <SelectPromptCheckbox prompt={prompt} />,
                            },
                            {
                                title: 'Prompt',
                                key: 'prompt',
                                render: (_, prompt) => (
                                    <div className="py-2 min-w-60 break-words">
                                        {/* A prompt is a sentence, so the link wraps instead of truncating like a name. */}
                                        <Button
                                            variant="link-foreground"
                                            size="inline"
                                            nativeButton={false}
                                            render={
                                                <LinkPrimitive
                                                    to={urls.webAnalyticsContentAutopilotPrompt(prompt.id)}
                                                />
                                            }
                                            className="whitespace-normal text-left font-semibold"
                                            data-attr="content-autopilot-prompt-open-detail"
                                        >
                                            {prompt.prompt}
                                        </Button>
                                        {prompt.branded ? (
                                            <AiVisibilityTag
                                                type="muted"
                                                className="ml-2 align-middle"
                                                title="This prompt names your brand, so answers to it almost always mention you."
                                            >
                                                Branded
                                            </AiVisibilityTag>
                                        ) : null}
                                        <PromptSearchesLine prompt={prompt} />
                                    </div>
                                ),
                            },
                            {
                                title: 'Topic',
                                key: 'topic',
                                render: (_, { topic }) =>
                                    topic ? (
                                        <span className="whitespace-nowrap">{topic}</span>
                                    ) : (
                                        <MutedCell>No topic</MutedCell>
                                    ),
                            },
                            {
                                title: 'Brands',
                                tooltip: 'The tracked brands the answers in the date range named, most named first.',
                                key: 'brands',
                                render: (_, { brand_coverage }) => (
                                    <ContentAutopilotPromptBrands brands={brand_coverage?.brands ?? []} />
                                ),
                            },
                            {
                                title: 'Relevancy',
                                tooltip: excludeOwnBrand
                                    ? 'The share of the answers in the date range that named a tracked competitor.'
                                    : 'The share of the answers in the date range that named any tracked brand.',
                                key: 'relevancy',
                                render: (_, { brand_coverage }) => (
                                    <ContentAutopilotRateBar rate={brand_coverage?.relevancy ?? null} />
                                ),
                            },
                            ...promptEngines.map((engine) => ({
                                title: <ContentAutopilotEngineLabel engine={engine} />,
                                tooltip: isNoSearchEngine(engine)
                                    ? `Whether ${engineLabel(engine)}'s last answer named your brand. It answers without searching the web, so it never links to your site.`
                                    : `Whether ${engineLabel(engine)}'s last answer linked to a page on your site.`,
                                key: `engine-${engine}`,
                                render: (_: unknown, prompt: AEOPromptApi) => checkTag(prompt, engine),
                            })),
                            {
                                title: 'Last checked',
                                key: 'last_checked_at',
                                render: (_, { last_checked_at }) =>
                                    last_checked_at ? (
                                        <TZLabel time={last_checked_at} className="whitespace-nowrap" />
                                    ) : (
                                        <MutedCell>Never</MutedCell>
                                    ),
                            },
                            {
                                title: 'Active',
                                key: 'active',
                                render: (_, { id, active, archived_at }) =>
                                    archived_at ? (
                                        <AiVisibilityTag type="muted">Archived</AiVisibilityTag>
                                    ) : (
                                        <ContentAutopilotPromptActiveSwitch promptId={id} active={active} />
                                    ),
                            },
                        ]}
                    />
                </AiVisibilityCard>
            )}
        </section>
    )
}
