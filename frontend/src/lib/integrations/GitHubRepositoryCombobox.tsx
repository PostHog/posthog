import { useActions, useValues } from 'kea'
import { useId, useRef, useState } from 'react'

import { IconGithub } from '@posthog/icons'
import {
    Badge,
    Button,
    Combobox,
    ComboboxContent,
    ComboboxEmpty,
    ComboboxItem,
    ComboboxList,
    ComboboxTrigger,
} from '@posthog/quill'

import type { GitHubRepoApi } from 'products/integrations/frontend/generated/api.schemas'

import { ComboboxLoadMoreFooter, ComboboxSearchField } from './ComboboxSearchChrome'
import { githubRepositorySearchLogic } from './githubRepositorySearchLogic'

export interface GitHubRepositoryComboboxProps {
    integrationId: number
    /** Selected repository in `owner/repo` format, or empty when nothing is picked. */
    value: string
    onChange: (value: string | null) => void
    disabled?: boolean
    disabledReason?: string
    placeholder?: string
    /** When true, prepends a "— No repository —" item so users can explicitly clear the selection. */
    showNoneOption?: boolean
    repositoryFilter?: (repository: GitHubRepoApi) => boolean
    /** Label each repository "Public" or "Private" so people know what they are about to pick. */
    showVisibility?: boolean
    /** Load every page. The default picker stops after the first page and waits for "Load more". */
    loadAll?: boolean
    fullWidth?: boolean
    triggerClassName?: string
    contentSide?: 'top' | 'bottom'
    contentClassName?: string
    defaultOpen?: boolean
}

/**
 * GitHub repository picker built on Quill's Combobox, mirroring the PostHog Desktop repo picker: a button
 * trigger, an in-popover search field driving server-side search, a paginated "Load more" footer, and a
 * refresh control. Searching and pagination are delegated to {@link githubRepositorySearchLogic} so large
 * accounts never load the full repository list up front.
 */
const NONE_SENTINEL = '\x00none'

export function GitHubRepositoryCombobox({
    integrationId,
    value,
    onChange,
    disabled = false,
    disabledReason,
    placeholder = 'Select repository...',
    showNoneOption = false,
    repositoryFilter,
    showVisibility = false,
    loadAll = false,
    fullWidth = false,
    triggerClassName,
    contentSide = 'bottom',
    contentClassName,
    defaultOpen = false,
}: GitHubRepositoryComboboxProps): JSX.Element {
    const logic = githubRepositorySearchLogic({ id: integrationId, loadAll })
    const { repositories, loading, hasMore, searchQuery, error } = useValues(logic)
    const visibleRepositories = repositoryFilter ? repositories.filter(repositoryFilter) : repositories
    const repositoryNames = visibleRepositories.map((repo) => repo.full_name)
    const privateByName = showVisibility
        ? new Map(visibleRepositories.map((repo) => [repo.full_name, repo.private]))
        : undefined
    const { setSearchQuery, loadMore, refresh } = useActions(logic)

    const triggerRef = useRef<HTMLButtonElement>(null)
    const disabledReasonId = useId()
    const isDisabled = disabled || !!disabledReason
    const [open, setOpen] = useState(defaultOpen)

    const trimmedSearchQuery = searchQuery.trim()
    // Keep the selected target visible while searching, loading, or refreshing.
    const showInlineLoadingState = open && loading

    const items = showNoneOption ? [NONE_SENTINEL, ...repositoryNames] : repositoryNames

    return (
        <Combobox
            items={items}
            // Server-side search already filtered the list; don't let the combobox re-filter by input value.
            filter={null}
            value={value || null}
            onValueChange={(next: string | null) => onChange(next === NONE_SENTINEL ? null : next || null)}
            open={open}
            onOpenChange={(nextOpen: boolean) => {
                setOpen(nextOpen)
                // Reset back to the full list on the next open rather than on close: clearing the search
                // while closing would empty the list and flip the trigger to a loading state for the
                // debounce window, flickering the picker every time it's dismissed after a search.
                if (nextOpen && trimmedSearchQuery.length > 0) {
                    setSearchQuery('')
                }
            }}
            inputValue={searchQuery}
            onInputValueChange={(next: string) => setSearchQuery(next)}
            disabled={isDisabled}
        >
            <ComboboxTrigger
                render={
                    <Button
                        ref={triggerRef}
                        variant="outline"
                        size="sm"
                        disabled={isDisabled}
                        aria-label="Repository"
                        aria-describedby={disabledReason ? disabledReasonId : undefined}
                        className={triggerClassName ?? (fullWidth ? 'min-h-10 w-full justify-start' : undefined)}
                    >
                        <IconGithub className="shrink-0" />
                        <span className="min-w-0 truncate">{value || placeholder}</span>
                    </Button>
                }
            />
            <ComboboxContent
                anchor={triggerRef}
                side={contentSide}
                sideOffset={6}
                className={contentClassName ?? 'min-w-[280px]'}
            >
                <ComboboxSearchField
                    itemsLabel="repositories"
                    loading={loading}
                    disabled={isDisabled}
                    onRefresh={refresh}
                />
                <ComboboxEmpty>
                    {showInlineLoadingState
                        ? 'Loading repositories...'
                        : (error ??
                          (hasMore
                              ? 'No available repositories in these results. Load more to keep looking.'
                              : 'No repositories found.'))}
                </ComboboxEmpty>
                <ComboboxList>
                    {(repo: string) =>
                        repo === NONE_SENTINEL ? (
                            <ComboboxItem key={repo} value={repo}>
                                No repository
                            </ComboboxItem>
                        ) : (
                            <ComboboxItem key={repo} value={repo}>
                                <span className="min-w-0 break-all">{repo}</span>
                                {privateByName?.get(repo) !== undefined ? (
                                    <Badge className="ml-auto shrink-0">
                                        {privateByName.get(repo) ? 'Private' : 'Public'}
                                    </Badge>
                                ) : null}
                            </ComboboxItem>
                        )
                    }
                </ComboboxList>

                {hasMore && !loadAll && (
                    <ComboboxLoadMoreFooter
                        loadedCount={repositoryNames.length}
                        itemsLabel="repositories"
                        searching={!!trimmedSearchQuery}
                        loading={loading}
                        onLoadMore={loadMore}
                    />
                )}
            </ComboboxContent>
            {disabledReason && (
                <p id={disabledReasonId} className="mb-0 mt-1 text-xs text-muted" role="status">
                    {disabledReason}
                </p>
            )}
        </Combobox>
    )
}
