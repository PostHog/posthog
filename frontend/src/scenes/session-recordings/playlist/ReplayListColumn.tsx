import { useActions, useValues } from 'kea'
import { ReactNode, useEffect } from 'react'

import { IconSidebarClose } from '@posthog/icons'
import { Badge, Button, Tabs, TabsList, TabsTrigger } from '@posthog/quill'

import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'

import { ReplayCollectionsSegment } from './ReplayCollectionsSegment'
import { ReplayListPicksMode, ReplayListSegment, replayListColumnLogic } from './replayListColumnLogic'

export interface ReplayListColumnProps {
    logicKey: string
    recordingsList: ReactNode
    /** The Highlights list, when the picks experiment offers one. */
    picksList?: ReactNode
    picksMode: ReplayListPicksMode
    collections?: boolean
    unwatchedPicksCount?: number
    onPicksSelected?: (selected: boolean) => void
}

export function ReplayListColumn({
    logicKey,
    recordingsList,
    picksList,
    picksMode,
    collections = false,
    unwatchedPicksCount = 0,
    onPicksSelected,
}: ReplayListColumnProps): JSX.Element {
    const logic = replayListColumnLogic({ logicKey })
    const { effectiveSegmentFor, openCollectionShortId } = useValues(logic)
    const { setPlaylistCollapsed } = useActions(playerSettingsLogic)
    const { setSegment, settleSegment } = useActions(logic)

    const segment = effectiveSegmentFor(picksMode)
    useEffect(() => {
        settleSegment(picksMode)
    }, [picksMode, settleSegment])
    const collapseInTabRow = segment === 'picks' || (segment === 'collections' && !openCollectionShortId)

    const options: { value: ReplayListSegment; label: ReactNode; dataAttr: string }[] = [
        ...(picksList
            ? [
                  {
                      value: 'picks' as const,
                      label: (
                          <>
                              Highlights
                              {unwatchedPicksCount > 0 && (
                                  <Badge className="bg-(--primary) text-(--primary-foreground) group-data-active/button:bg-(--primary-foreground) group-data-active/button:text-(--primary)">
                                      {unwatchedPicksCount}
                                  </Badge>
                              )}
                          </>
                      ),
                      dataAttr: 'list-segment-picks',
                  },
              ]
            : []),
        { value: 'recordings' as const, label: 'All recordings', dataAttr: 'list-segment-recordings' },
        ...(collections
            ? [{ value: 'collections' as const, label: 'Collections', dataAttr: 'list-segment-collections' }]
            : []),
    ]

    return (
        <div className="flex flex-col h-full min-h-0">
            {options.length > 1 && (
                <div data-quill className="mb-2 flex shrink-0 items-center gap-1 text-foreground">
                    <Tabs
                        value={segment}
                        onValueChange={(value) => {
                            const next = value as ReplayListSegment
                            setSegment(next)
                            if ((next === 'picks') !== (segment === 'picks')) {
                                onPicksSelected?.(next === 'picks')
                            }
                        }}
                        className="min-w-0 flex-1"
                    >
                        <TabsList className="w-full [--quill-tabs-active-bg:var(--primary)]">
                            {options.map((option) => (
                                <TabsTrigger
                                    key={option.value}
                                    value={option.value}
                                    className="text-xs data-active:text-(--primary-foreground)"
                                    data-attr={option.dataAttr}
                                >
                                    {option.label}
                                </TabsTrigger>
                            ))}
                        </TabsList>
                    </Tabs>
                    {collapseInTabRow && (
                        <Button
                            size="icon-sm"
                            onClick={() => setPlaylistCollapsed(true)}
                            tooltip="Collapse playlist"
                            aria-label="Collapse playlist"
                            data-attr="collapse-playlist"
                        >
                            <IconSidebarClose className="rotate-180" />
                        </Button>
                    )}
                </div>
            )}
            <div className="flex flex-col flex-1 min-h-0">
                {segment === 'picks' ? (
                    picksList
                ) : segment === 'collections' ? (
                    <ReplayCollectionsSegment logicKey={logicKey} />
                ) : (
                    recordingsList
                )}
            </div>
        </div>
    )
}
