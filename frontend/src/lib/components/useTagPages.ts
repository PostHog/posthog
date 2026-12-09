import { useActions, useValues } from 'kea'
import { useCallback, useEffect, useMemo } from 'react'

import api, { PaginatedResponse } from 'lib/api'
import { ApiError } from 'lib/api-error'
import { projectLogic } from 'scenes/projectLogic'

import { tagsDetailsList } from '~/generated/core/api'

import { LoadTags, TagOption, TagPage, excludingTags, tagSelectLogic } from './tagSelectLogic'

const TAGS_PER_PAGE = 100

async function loadProjectTagPage(projectId: number, search: string, offset: number): Promise<TagPage> {
    const params = { search, limit: TAGS_PER_PAGE, offset }
    const page = await tagsDetailsList(String(projectId), params).catch(async (error: unknown) => {
        if (!(error instanceof ApiError) || error.status !== 404) {
            throw error
        }
        // Older servers can still serve tag names while the detailed route rolls out.
        const query = new URLSearchParams({ search, limit: String(params.limit), offset: String(offset) })
        // nosemgrep: prefer-codegen-api -- The legacy collection has no generated client for its string-list response.
        const legacyPage: PaginatedResponse<string> = await api.get(`api/projects/${projectId}/tags?${query}`)
        return { ...legacyPage, results: legacyPage.results.map((tag) => ({ tag })) }
    })
    return {
        results: page.results,
        hasMore: page.next != null,
        nextOffset: offset + page.results.length,
    }
}

export function useTagSource(options?: TagOption[], customLoadTags?: LoadTags): LoadTags {
    const { currentProjectId } = useValues(projectLogic)
    return useCallback<LoadTags>(
        async (query, offset, isStale) => {
            if (options) {
                const matches = options.filter((option) => option.tag.toLowerCase().includes(query.toLowerCase()))
                return {
                    results: matches.slice(offset, offset + TAGS_PER_PAGE),
                    hasMore: offset + TAGS_PER_PAGE < matches.length,
                }
            }
            if (customLoadTags) {
                return customLoadTags(query, offset, isStale)
            }
            if (currentProjectId == null) {
                return { results: [], hasMore: false }
            }
            return loadProjectTagPage(currentProjectId, query, offset)
        },
        [options, customLoadTags, currentProjectId]
    )
}

/** `exclude` must be defined outside the component, because a new function on each render starts a new search. */
export function useTagSourceExcluding(exclude: (tag: string) => boolean): LoadTags {
    const projectTags = useTagSource()
    return useMemo(() => excludingTags(projectTags, exclude), [projectTags, exclude])
}

export interface TagPages {
    tags: TagOption[]
    search: string
    open: boolean
    awaitingFirstPage: boolean
    pageLoading: boolean
    error: string | null
    setOpen: (open: boolean) => void
    setSearch: (search: string) => void
    loadMore: () => void
    retry: () => void
}

export function useTagPages(logicKey: string, loadTags?: LoadTags): TagPages {
    const logic = tagSelectLogic({ logicKey })
    const {
        awaitingFirstPage,
        nextOffset,
        requestEpoch,
        search,
        showPopover,
        tagPageError,
        tagPageLoading,
        tagResults,
    } = useValues(logic)
    const { loadMoreTags, loadTagPage, setSearch, setShowPopover } = useActions(logic)
    const projectSource = useTagSource()
    const source = loadTags ?? projectSource

    useEffect(() => {
        if (showPopover) {
            loadTagPage({ search, offset: 0, loadTags: source, requestEpoch })
        }
    }, [showPopover, search, source, loadTagPage, requestEpoch])

    return {
        tags: tagResults,
        search,
        open: showPopover,
        awaitingFirstPage,
        pageLoading: tagPageLoading,
        error: tagPageError,
        // LemonInputSelect refocuses after every pick. A repeat open would reset the paging state without loading a page.
        setOpen: (next) => {
            if (next !== showPopover) {
                setShowPopover(next)
            }
        },
        // Some inputs report a cleared search as they close, which would leave the next open waiting for a page nobody asked for.
        // Typing into a closed input reports the text before the open, so a non-empty search opens it.
        setSearch: (next) => {
            if (!showPopover && !next) {
                return
            }
            if (!showPopover) {
                setShowPopover(true)
            }
            setSearch(next)
        },
        loadMore: () => loadMoreTags(source),
        retry: () => loadTagPage({ search, offset: nextOffset, loadTags: source, requestEpoch }),
    }
}
