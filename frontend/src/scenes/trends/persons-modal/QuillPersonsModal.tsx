import { useActions, useValues } from 'kea'
import { router } from 'kea-router'

import { IconChevronDown } from '@posthog/icons'
import {
    Button,
    ButtonGroup,
    CardGroup,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Empty,
    EmptyDescription,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Skeleton,
    Spinner,
    Text,
} from '@posthog/quill'

import { exportsLogic } from 'lib/components/ExportButton/exportsLogic'
import ViewRecordingsPlaylistButton from 'lib/components/ViewRecordingButton/ViewRecordingsPlaylistButton'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { pluralize } from 'lib/utils/strings'
import { AnalyticsSearchInput } from 'scenes/analytics/AnalyticsSearchInput'
import { InsightErrorState, InsightValidationError } from 'scenes/insights/EmptyStates'
import { teamLogic } from 'scenes/teamLogic'

import { MAX_SELECT_RETURNED_ROWS } from '~/queries/nodes/DataTable/DataTableExport'
import { extractValidationErrorCode } from '~/queries/nodes/InsightViz/utils'
import { ExporterFormat } from '~/types'

import {
    ActorsQuerySelect,
    ActorsQuerySelectValue,
    actorPropertiesTimelineQuery,
    actorRecordingList,
    actorsExportContext,
    actorsExportDisabledReason,
    actorsQuerySelects,
    actorsSearchPlaceholder,
    actorsSummary,
} from './persons-modal-utils'
import { PersonModalLogicProps, personsModalLogic } from './personsModalLogic'
import { QuillActorRow } from './QuillActorRow'
import { QuillMissingPersonsAlert } from './QuillMissingPersonsAlert'
import { QuillSaveCohortModal } from './QuillSaveCohortModal'

interface QuillPersonsModalProps {
    logicProps: PersonModalLogicProps
    title: React.ReactNode
    urls?: { label: string | JSX.Element; value: string }[]
    urlsIndex: number
    onUrlsIndexChange: (index: number) => void
    originalUrl: string
    onAfterClose?: () => void
}

interface FooterAction {
    key: string
    label: string
    dataAttr: string
    onClick: () => void
    to?: string
    targetBlank?: boolean
    disabledReason?: string
    description?: string
}

function runMenuAction(action: FooterAction): void {
    action.onClick()
    if (action.to) {
        if (action.targetBlank) {
            newInternalTab(action.to)
        } else {
            router.actions.push(action.to)
        }
    }
}

export function QuillPersonsModal({
    logicProps,
    title,
    urls,
    urlsIndex,
    onUrlsIndexChange,
    originalUrl,
    onAfterClose,
}: QuillPersonsModalProps): JSX.Element {
    const logic = personsModalLogic(logicProps)
    const {
        query,
        actors,
        actorsResponseLoading,
        actorsResponse,
        errorObject,
        validationError,
        insightActorsQueryOptions,
        searchTerm,
        actorLabel,
        isCohortModalOpen,
        isModalOpen,
        missingActorsCount,
        propertiesTimelineQuery,
        insightEventsQueryUrl,
        exploreUrl,
        actorsQuery,
        recordingFilters,
        playerRecordingList,
        hasMoreActorsToLoad,
    } = useValues(logic)
    const { updateActorsQuery, setSearchTerm, saveAsCohort, setIsCohortModalOpen, closeModal, loadNextActors } =
        useActions(logic)
    const { currentTeam } = useValues(teamLogic)
    const { startExport } = useActions(exportsLogic)

    const { totalActorsCount, hasGroups, hasSessions, canSaveAsCohort } = actorsSummary(actors, missingActorsCount)

    const footerActions: FooterAction[] = []
    if (exploreUrl) {
        footerActions.push({
            key: 'new-insight',
            label: 'Open as new insight',
            dataAttr: 'person-modal-new-insight',
            to: exploreUrl,
            onClick: closeModal,
        })
    }
    if (insightEventsQueryUrl) {
        footerActions.push({
            key: 'view-events',
            label: 'View events',
            dataAttr: 'person-modal-view-events',
            to: insightEventsQueryUrl,
            targetBlank: true,
            onClick: closeModal,
        })
    }
    if (actors.length > 0) {
        footerActions.push({
            key: 'download-csv',
            label: 'Download CSV',
            dataAttr: 'person-modal-download-csv',
            onClick: () =>
                startExport({
                    export_format: ExporterFormat.CSV,
                    export_context: actorsExportContext(query, actorsQuery, originalUrl),
                }),
            disabledReason: actorsExportDisabledReason(),
            description: `Up to ${MAX_SELECT_RETURNED_ROWS} persons will be exported`,
        })
    }
    if (canSaveAsCohort) {
        footerActions.push({
            key: 'save-as-cohort',
            label: 'Save as cohort…',
            dataAttr: 'person-modal-save-as-cohort',
            onClick: () => setIsCohortModalOpen(true),
        })
    }
    const [mainAction, ...menuActions] = footerActions

    const selects: ActorsQuerySelect[] = [
        ...(urls
            ? [
                  {
                      key: 'urls',
                      value: urlsIndex,
                      options: urls.map((url, index) => ({ value: index, label: url.label })),
                      onChange: (v: ActorsQuerySelectValue | null) => {
                          if (typeof v === 'number' && v >= 0) {
                              onUrlsIndexChange(v)
                          }
                      },
                  },
              ]
            : []),
        ...(query ? actorsQuerySelects(insightActorsQueryOptions, query, updateActorsQuery) : []),
    ]

    return (
        <QuillSurfaceContext.Provider value={true}>
            <Credenza
                open={isModalOpen}
                onOpenChange={(open) => {
                    if (!open) {
                        closeModal()
                    }
                }}
                onOpenChangeComplete={(open) => {
                    if (!open) {
                        onAfterClose?.()
                    }
                }}
            >
                <CredenzaContent className="sm:max-w-150" data-attr="persons-modal">
                    <CredenzaHeader>
                        <CredenzaTitle>{title}</CredenzaTitle>
                    </CredenzaHeader>
                    <CredenzaBody viewportClassName="flex flex-col gap-2">
                        {actorsResponse && !!missingActorsCount && !hasGroups && (
                            <QuillMissingPersonsAlert actorLabel={actorLabel} missingActorsCount={missingActorsCount} />
                        )}

                        <AnalyticsSearchInput
                            value={searchTerm}
                            onChange={setSearchTerm}
                            label={actorsSearchPlaceholder(hasGroups, hasSessions)}
                            placeholder={actorsSearchPlaceholder(hasGroups, hasSessions)}
                            dataAttr="persons-modal-search"
                            className="w-full"
                        />

                        {selects.map((select) => (
                            <QuillActorsQuerySelect key={select.key} select={select} />
                        ))}

                        <div className="flex flex-wrap items-center justify-between gap-2">
                            {actorsResponseLoading ? (
                                <Text size="xs" variant="muted" className="flex items-center gap-2" render={<span />}>
                                    <Spinner />
                                    <span>Loading {actorLabel.plural}...</span>
                                </Text>
                            ) : (
                                <Text size="xs" variant="muted" render={<span />}>
                                    {hasMoreActorsToLoad ? <span>More than </span> : null}
                                    <Text size="xs" weight="semibold" render={<span />}>
                                        {`${totalActorsCount || 'No'} unique ${pluralize(
                                            totalActorsCount,
                                            actorLabel.singular,
                                            actorLabel.plural,
                                            false
                                        )}`}
                                    </Text>
                                </Text>
                            )}
                            <ViewRecordingsPlaylistButton
                                filters={recordingFilters}
                                size="small"
                                type="secondary"
                                tooltip={
                                    <>
                                        View all recordings for <strong>{title}</strong>
                                    </>
                                }
                                onClick={() => {}}
                            />
                        </div>

                        {errorObject ? (
                            validationError ? (
                                <InsightValidationError
                                    query={query}
                                    detail={validationError}
                                    validationErrorCode={extractValidationErrorCode(errorObject)}
                                />
                            ) : (
                                <InsightErrorState query={query} />
                            )
                        ) : actors.length > 0 ? (
                            <CardGroup>
                                {actors.map((actor) => (
                                    <QuillActorRow
                                        key={actor.id}
                                        actor={actor}
                                        recordingList={actorRecordingList(
                                            actor,
                                            playerRecordingList,
                                            hasMoreActorsToLoad
                                        )}
                                        propertiesTimelineQuery={actorPropertiesTimelineQuery(
                                            actor,
                                            propertiesTimelineQuery,
                                            currentTeam?.person_on_events_querying_enabled
                                        )}
                                    />
                                ))}
                            </CardGroup>
                        ) : actorsResponseLoading ? (
                            <div className="flex flex-col gap-2" aria-label={`Loading ${actorLabel.plural}`}>
                                <Skeleton className="h-12 w-full" />
                                <Skeleton className="h-12 w-full" />
                                <Skeleton className="h-12 w-full" />
                            </div>
                        ) : (
                            <Empty data-attr="persons-modal-no-matches">
                                <EmptyDescription>
                                    We couldn't find any matching {actorLabel.plural} for this data point.
                                </EmptyDescription>
                            </Empty>
                        )}

                        {hasMoreActorsToLoad && (
                            <div className="flex justify-center">
                                <Button variant="outline" onClick={loadNextActors} loading={actorsResponseLoading}>
                                    Load more {actorLabel.plural}
                                </Button>
                            </div>
                        )}
                    </CredenzaBody>
                    {mainAction && (
                        <CredenzaFooter>
                            <ButtonGroup>
                                <Button
                                    variant="primary"
                                    onClick={mainAction.onClick}
                                    disabledReason={mainAction.disabledReason}
                                    tooltip={mainAction.description}
                                    data-attr={mainAction.dataAttr}
                                    {...(mainAction.to
                                        ? {
                                              nativeButton: false,
                                              render: (
                                                  <LinkPrimitive
                                                      to={mainAction.to}
                                                      target={mainAction.targetBlank ? '_blank' : undefined}
                                                  />
                                              ),
                                          }
                                        : {})}
                                >
                                    {mainAction.label}
                                </Button>
                                {menuActions.length > 0 && (
                                    <DropdownMenu>
                                        <DropdownMenuTrigger
                                            render={
                                                <Button
                                                    variant="primary"
                                                    size="icon"
                                                    aria-label="More actions"
                                                    tooltip="More actions"
                                                    data-attr="persons-modal-more-actions"
                                                />
                                            }
                                        >
                                            <IconChevronDown />
                                        </DropdownMenuTrigger>
                                        <DropdownMenuContent align="end">
                                            {menuActions.map((action) => (
                                                <DropdownMenuItem
                                                    key={action.key}
                                                    onClick={() => runMenuAction(action)}
                                                    disabledReason={action.disabledReason}
                                                    description={action.description}
                                                    data-attr={action.dataAttr}
                                                >
                                                    {action.label}
                                                </DropdownMenuItem>
                                            ))}
                                        </DropdownMenuContent>
                                    </DropdownMenu>
                                )}
                            </ButtonGroup>
                        </CredenzaFooter>
                    )}
                </CredenzaContent>
            </Credenza>
            <QuillSaveCohortModal
                onSave={(cohortTitle) => saveAsCohort(cohortTitle)}
                onCancel={() => setIsCohortModalOpen(false)}
                isOpen={isCohortModalOpen}
            />
        </QuillSurfaceContext.Provider>
    )
}

function QuillActorsQuerySelect({ select }: { select: ActorsQuerySelect }): JSX.Element {
    return (
        <Select<ActorsQuerySelectValue> items={select.options} value={select.value} onValueChange={select.onChange}>
            <SelectTrigger className="w-full">
                <SelectValue />
            </SelectTrigger>
            <SelectContent>
                {select.options.map((option) => (
                    <SelectItem key={String(option.value)} value={option.value}>
                        {option.label}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}
