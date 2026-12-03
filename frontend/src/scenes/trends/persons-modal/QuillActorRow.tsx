import { useState } from 'react'

import {
    Badge,
    Button,
    Card,
    CardContent,
    Collapsible,
    CollapsibleContent,
    CollapsibleHeader,
    CollapsibleTrigger,
    Separator,
    Tabs,
    TabsContent,
    TabsList,
    TabsTrigger,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { CopyToClipboardInline } from 'lib/components/CopyToClipboard'
import { PropertiesTable } from 'lib/components/PropertiesTable'
import { PropertiesTimeline } from 'lib/components/PropertiesTimeline'
import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import ViewRecordingButton, { RecordingPlayerType } from 'lib/components/ViewRecordingButton/ViewRecordingButton'
import { isGroupType, isSessionType } from 'lib/utils/guards'
import { midEllipsis, pluralize } from 'lib/utils/strings'
import type { SessionPlayerModalRecordingList } from 'scenes/session-recordings/player/modal/sessionPlayerModalLogic'

import { InsightActorsQuery } from '~/queries/schema/schema-general'
import { ActorType, PropertyDefinitionType } from '~/types'

import { GroupActorDisplay, groupDisplayId } from 'products/persons/frontend/components/GroupActorDisplay'
import { PersonDisplay } from 'products/persons/frontend/components/PersonDisplay'
import { asDisplay, pickBestPersonDistinctId } from 'products/persons/frontend/person-utils'

import { SessionActorDisplay } from './SessionActorDisplay'

interface QuillActorRowProps {
    actor: ActorType
    recordingList?: SessionPlayerModalRecordingList
    /** The clicked data point's actors query, when the timeline supports it and the actor is a person. */
    propertiesTimelineQuery?: InsightActorsQuery
}

/** Quill version of `ActorRow`: one actor of the quill persons modal, which expands to its properties and recordings. */
export function QuillActorRow({ actor, recordingList, propertiesTimelineQuery }: QuillActorRowProps): JSX.Element {
    const [expanded, setExpanded] = useState(false)
    const [tab, setTab] = useState('properties')
    const isSession = isSessionType(actor)
    const name = isGroupType(actor)
        ? groupDisplayId(actor.group_key, actor.properties)
        : isSession && actor.person
          ? asDisplay(actor.person)
          : asDisplay(actor)
    // The most human-readable distinct ID, for the person row's copyable subtitle
    const bestDistinctId =
        !isGroupType(actor) && !isSessionType(actor) ? pickBestPersonDistinctId(actor.distinct_ids) : undefined

    const matchedRecordings = actor.matched_recordings || []

    return (
        <Card size="sm">
            <Collapsible open={expanded} onOpenChange={setExpanded}>
                <CardContent className="flex flex-col gap-2">
                    <CollapsibleHeader>
                        <CollapsibleTrigger iconOnly data-attr={`persons-modal-expand-${actor.id}`}>
                            {expanded ? 'Show less' : 'Show more'}
                        </CollapsibleTrigger>

                        {!isSession && <QuillPersonAvatar name={name} />}

                        <div className="min-w-0 flex-1">
                            {isGroupType(actor) ? (
                                <Text size="xs" weight="semibold" render={<div />}>
                                    <GroupActorDisplay actor={actor} />
                                </Text>
                            ) : isSession ? (
                                <SessionActorDisplay actor={actor} />
                            ) : (
                                <>
                                    <Text size="xs" weight="semibold" render={<div />}>
                                        <PersonDisplay person={actor} withIcon={false} />
                                    </Text>
                                    {bestDistinctId && (
                                        <CopyToClipboardInline
                                            explicitValue={bestDistinctId}
                                            iconPosition="end"
                                            className="text-xs text-muted-foreground"
                                        >
                                            {midEllipsis(bestDistinctId, 32)}
                                        </CopyToClipboardInline>
                                    )}
                                </>
                            )}
                        </div>

                        {actor.value_at_data_point !== null && (
                            <Tooltip>
                                <TooltipTrigger render={<Badge className="tabular-nums" />}>
                                    {actor.value_at_data_point.toLocaleString()}
                                </TooltipTrigger>
                                <TooltipContent>{`${name}'s value for this data point.`}</TooltipContent>
                            </Tooltip>
                        )}

                        <div className="shrink-0">
                            {isSession ? (
                                <ViewRecordingButton
                                    sessionId={actor.id}
                                    checkIfViewed={true}
                                    type="secondary"
                                    size="small"
                                    openPlayerIn={RecordingPlayerType.Modal}
                                    hasRecording={true}
                                    recordingList={recordingList}
                                />
                            ) : matchedRecordings.length > 1 ? (
                                <Button
                                    variant="outline"
                                    onClick={() => {
                                        setExpanded(true)
                                        setTab('recordings')
                                    }}
                                >
                                    {`${matchedRecordings.length} recordings`}
                                </Button>
                            ) : (
                                <ViewRecordingButton
                                    sessionId={matchedRecordings[0]?.session_id}
                                    checkIfViewed={matchedRecordings.length > 0}
                                    matchingEvents={
                                        matchedRecordings[0]
                                            ? [
                                                  {
                                                      events: matchedRecordings[0].events,
                                                      session_id: matchedRecordings[0].session_id,
                                                  },
                                              ]
                                            : undefined
                                    }
                                    type="secondary"
                                    size="small"
                                    openPlayerIn={RecordingPlayerType.Modal}
                                    hasRecording={matchedRecordings.length > 0}
                                    recordingList={recordingList}
                                />
                            )}
                        </div>
                    </CollapsibleHeader>

                    <CollapsibleContent>
                        <Tabs value={tab} onValueChange={(value) => setTab(String(value))}>
                            <TabsList variant="line">
                                <TabsTrigger value="properties">Properties</TabsTrigger>
                                {isSession && actor.person ? (
                                    <TabsTrigger value="person">Person</TabsTrigger>
                                ) : (
                                    <TabsTrigger value="recordings">Recordings</TabsTrigger>
                                )}
                            </TabsList>
                            <TabsContent value="properties">
                                {propertiesTimelineQuery && actor.type === 'person' ? (
                                    <PropertiesTimeline actor={actor} query={propertiesTimelineQuery} />
                                ) : (
                                    <PropertiesTable
                                        type={actor.type as PropertyDefinitionType}
                                        properties={actor.properties}
                                    />
                                )}
                            </TabsContent>
                            {isSession && actor.person ? (
                                <TabsContent value="person">
                                    <PropertiesTable
                                        type={PropertyDefinitionType.Person}
                                        properties={actor.person.properties}
                                    />
                                </TabsContent>
                            ) : (
                                <TabsContent value="recordings" className="flex flex-col gap-2 pt-2">
                                    <Text size="xs" weight="medium" render={<span />}>
                                        {pluralize(matchedRecordings.length, 'matched recording')}
                                    </Text>
                                    <ul className="m-0 flex list-none flex-col p-0">
                                        {matchedRecordings.map((recording, i) => (
                                            <li key={i} className="flex flex-col">
                                                <Separator />
                                                <ViewRecordingButton
                                                    sessionId={recording.session_id}
                                                    matchingEvents={[
                                                        { events: recording.events, session_id: recording.session_id },
                                                    ]}
                                                    label={`View recording ${i + 1}`}
                                                    checkIfViewed={true}
                                                    openPlayerIn={RecordingPlayerType.Modal}
                                                    recordingList={
                                                        recordingList && {
                                                            ...recordingList,
                                                            position:
                                                                recordingList.position +
                                                                matchedRecordings
                                                                    .slice(0, i)
                                                                    .filter((r) => r.session_id).length,
                                                        }
                                                    }
                                                    fullWidth={true}
                                                />
                                            </li>
                                        ))}
                                    </ul>
                                </TabsContent>
                            )}
                        </Tabs>
                    </CollapsibleContent>
                </CardContent>
            </Collapsible>
        </Card>
    )
}
