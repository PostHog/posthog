import { useQueryClient } from '@tanstack/react-query'
import { useFocusEffect, useRouter } from 'expo-router'
import { type ReactElement, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { RefreshControl, SectionList, Text, View } from 'react-native'
import { useProjectScope } from '@/auth/useProjectScope'
import type { RowAnchor } from '@/features/inbox/contextMenuPlacement'
import { useToasts, ViewsToast } from '@/features/views/ViewsToast'
import { track } from '@/lib/analytics'
import { useNow } from '@/lib/useNow'
import type { ChatListItem } from '@/model/types'
import { groupedRowLayout, groupPosition } from '@/ui/GroupedListRow'
import { ArchiveIcon } from '@/ui/icons/ArchiveIcon'
import { ChatBubbleIcon } from '@/ui/icons/ChatBubbleIcon'
import { SearchIcon } from '@/ui/icons/SearchIcon'
import { WarningIcon } from '@/ui/icons/WarningIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { SearchField } from '@/ui/SearchField'
import { LoadingView, StateView } from '@/ui/StateView'
import { createStyles, useColors } from '@/ui/theme'
import { iconSizes, layout, type } from '@/ui/tokens'
import { topOffset, useScreenInsets, useTabBottomOffset } from '@/ui/useScreenInsets'

import { ChatErrorNotice } from '../chat/ChatErrorNotice'
import { toChatError } from '../chat/chatErrors'
import type { ChatSheetEntry } from '../chat/chatSheetEvents'
import { TabPageHeading } from '../tabs/TabPageHeading'
import { TABS_HEADER_BOTTOM, TABS_PAGE_TOP } from '../tabs/TabsHeader'
import { useTabHeader } from '../tabs/tabHeaderStore'
import { ChatRow } from './ChatRow'
import { ChatRowMenu, type ChatRowMenuTarget } from './ChatRowMenu'
import { filterChats, groupChats } from './chatGroups'
import { conversationListKeys, sessionListKeys, useArchiveChat, useChatList } from './hooks'

interface ChatSection {
    label: string
    data: ChatListItem[]
}

function keyFor(item: ChatListItem): string {
    return item.id
}

const SEARCH_SETTLE_MS = 600

function useSearchEvent(search: string, resultCount: number): void {
    const tracked = useRef('')
    const query = search.trim()
    useEffect(() => {
        if (!query || tracked.current === query) {
            return undefined
        }
        const timer = setTimeout(() => {
            tracked.current = query
            track('mobile_chats_searched', { query_length: query.length, result_count: resultCount })
        }, SEARCH_SETTLE_MS)
        return () => clearTimeout(timer)
    }, [query, resultCount])
}

export function ChatsScreen(): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const router = useRouter()
    const insets = useScreenInsets()
    const tabBottom = useTabBottomOffset()
    const now = useNow()
    const listRef = useRef<SectionList<ChatListItem, ChatSection>>(null)
    const query = useChatList()
    const scope = useProjectScope()
    const queryClient = useQueryClient()
    const [search, setSearch] = useState('')
    const [rowMenu, setRowMenu] = useState<ChatRowMenuTarget | null>(null)
    const toasts = useToasts()
    const archiveActions = useArchiveChat()

    // Closing the chat sheet refocuses this screen. Invalidating instead of refetching keeps the pull spinner hidden.
    // The first focus is the mount, where the queries already fetch, so invalidating there would restart them.
    const focusedBefore = useRef(false)
    useFocusEffect(
        useCallback(() => {
            if (!focusedBefore.current) {
                focusedBefore.current = true
                return
            }
            if (scope) {
                void queryClient.invalidateQueries({ queryKey: sessionListKeys.all(scope) })
                void queryClient.invalidateQueries({ queryKey: conversationListKeys.all(scope) })
            }
        }, [queryClient, scope])
    )

    const newChat = useCallback(() => {
        const entry: ChatSheetEntry = 'chats_empty'
        router.push({ pathname: '/chat', params: { entry } })
    }, [router])
    const searching = search.trim().length > 0
    const openChat = useCallback(
        (item: ChatListItem) => {
            const entry: ChatSheetEntry = searching ? 'chats_search' : 'chats_list'
            router.push({
                pathname: '/chat',
                params: {
                    [item.conversationId || item.kind === 'conversation' ? 'conversationId' : 'taskId']:
                        item.conversationId ?? item.sourceId,
                    entry,
                    origin: item.origin,
                },
            })
        },
        [router, searching]
    )
    const openRowMenu = useCallback((item: ChatListItem, anchor: RowAnchor) => {
        track('mobile_chat_row_menu_opened', { origin: item.origin, status: item.status })
        setRowMenu({ item, anchor })
    }, [])
    const restore = (item: ChatListItem): void => {
        track('mobile_chat_archive_undone', { origin: item.origin, status: item.status })
        archiveActions.restore(item).catch((error: unknown) => {
            track('mobile_chat_archive_failed', { action: 'restore', code: toChatError(error).kind })
            toasts.show("Couldn't restore this chat. Try again.")
        })
    }
    // The row leaves at once and the toast offers Undo. A failed request brings the row back with a message.
    const archive = (item: ChatListItem): void => {
        setRowMenu(null)
        track('mobile_chat_archived', { origin: item.origin, status: item.status })
        toasts.show('Chat archived', () => restore(item), ArchiveIcon)
        archiveActions.archive(item).catch((error: unknown) => {
            track('mobile_chat_archive_failed', { action: 'archive', code: toChatError(error).kind })
            toasts.show("Couldn't archive this chat. Try again.")
        })
    }
    const refresh = (trigger: 'pull' | 'retry'): void => {
        track('mobile_chats_refreshed', { trigger })
        void query.refetch()
    }
    useTabHeader('chats', {
        scrollToTop: () => listRef.current?.getScrollResponder()?.scrollTo({ y: 0, animated: true }),
        refreshing: query.isRefetching,
        hint: null,
        status: null,
        editing: null,
        editPins: null,
        filter: null,
    })

    const hasItems = (query.data?.length ?? 0) > 0
    const sections = useMemo<ChatSection[]>(
        () =>
            groupChats(filterChats(query.data ?? [], search), now).map((group) => ({
                label: group.label,
                data: group.items,
            })),
        [query.data, search, now]
    )
    useSearchEvent(
        search,
        sections.reduce((count, section) => count + section.data.length, 0)
    )

    // The kind only, because a server message can name the customer's host.
    const loadErrorCode = query.isError ? toChatError(query.error).kind : null
    useEffect(() => {
        if (loadErrorCode) {
            track('mobile_chats_load_failed', { code: loadErrorCode })
        }
    }, [loadErrorCode])

    // Keep the native refresh indicator below the pinned controls.
    const contentTop = topOffset(insets, TABS_PAGE_TOP)
    const refreshTop = topOffset(insets, TABS_HEADER_BOTTOM)

    const renderItem = useCallback(
        ({ item, index, section }: { item: ChatListItem; index: number; section: ChatSection }) => (
            <ChatRow
                item={item}
                position={groupPosition(index, section.data.length)}
                now={now}
                onOpen={openChat}
                onLongPress={openRowMenu}
            />
        ),
        [now, openChat, openRowMenu]
    )
    const renderSectionHeader = useCallback(
        ({ section }: { section: ChatSection }) => (
            <View style={styles.sectionHeader}>
                <Text style={styles.sectionLabel} accessibilityRole="header">
                    {section.label}
                </Text>
            </View>
        ),
        [styles]
    )

    const empty = query.isLoading ? (
        <LoadingView label="Loading your chats" />
    ) : query.isError ? (
        <StateView
            icon={<WarningIcon size={iconSizes.empty} color={colors.tertiary} />}
            title="Couldn't load your chats"
            message={query.error?.message ?? 'Check your connection and try again.'}
            actionLabel="Try again"
            onAction={() => refresh('retry')}
            testID="chats-error"
        />
    ) : hasItems ? (
        <StateView
            icon={<SearchIcon size={iconSizes.empty} color={colors.tertiary} />}
            title="No matches"
            message="No chat titles contain that text."
            actionLabel="Clear search"
            onAction={() => setSearch('')}
            testID="chats-no-matches"
        />
    ) : (
        <StateView
            icon={<ChatBubbleIcon size={iconSizes.empty} color={colors.tertiary} />}
            title="No chats yet"
            message="Chats you start show up here. Start one with New chat."
            actionLabel="New chat"
            onAction={newChat}
            testID="chats-empty"
        />
    )

    // An element, not a component, so typing does not remount the field and drop the keyboard.
    const listHeader = hasItems ? (
        <View style={styles.search}>
            {query.isError ? (
                <ChatErrorNotice
                    message="Some chats couldn't load. Try again to load the rest."
                    actions={
                        <Pressable44
                            disabled={query.isRefetching}
                            accessibilityRole="button"
                            accessibilityLabel="Retry loading chats"
                            onPress={() => refresh('retry')}
                        >
                            <Text style={styles.retry}>Try again</Text>
                        </Pressable44>
                    }
                />
            ) : null}
            <SearchField
                value={search}
                onChangeText={setSearch}
                placeholder="Search chats"
                testID="chats-search"
                shape="pill"
            />
        </View>
    ) : null

    return (
        <View style={styles.screen} testID="chats-screen">
            <SectionList
                ref={listRef}
                sections={sections}
                keyExtractor={keyFor}
                renderItem={renderItem}
                renderSectionHeader={renderSectionHeader}
                stickySectionHeadersEnabled={false}
                ListHeaderComponent={
                    <>
                        <TabPageHeading tab="chats" />
                        {listHeader}
                    </>
                }
                ListEmptyComponent={empty ?? undefined}
                keyboardShouldPersistTaps="handled"
                keyboardDismissMode="on-drag"
                contentContainerStyle={[styles.content, { paddingTop: contentTop, paddingBottom: tabBottom }]}
                refreshControl={
                    <RefreshControl
                        refreshing={query.isRefetching}
                        onRefresh={() => refresh('pull')}
                        tintColor={colors.tertiary}
                        progressBackgroundColor={colors.surface}
                        colors={[colors.tertiary]}
                        progressViewOffset={refreshTop}
                    />
                }
            />
            <ChatRowMenu target={rowMenu} onClose={() => setRowMenu(null)} onArchive={archive} />
            <ViewsToast toast={toasts.toast} onHide={toasts.hide} />
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    screen: {
        flex: 1,
        backgroundColor: colors.background,
    },
    content: {
        flexGrow: 1,
        paddingHorizontal: layout.detailGutter,
    },
    retry: { ...type.meta, color: colors.ink, padding: 8 },
    search: {
        marginTop: 4,
        marginBottom: 4,
    },
    sectionLabel: { ...type.bodySmallStrong, color: colors.secondary },
    sectionHeader: {
        paddingTop: 20,
        paddingBottom: 8,
        paddingHorizontal: groupedRowLayout.padding,
    },
}))
