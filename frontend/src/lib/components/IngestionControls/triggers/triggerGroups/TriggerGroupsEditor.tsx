import { useValues, useActions } from 'kea'
import { Form } from 'kea-forms'

import { IconChevronDown, IconFilter, IconPlus } from '@posthog/icons'
import {
    LemonBanner,
    LemonButton,
    LemonInput,
    LemonLabel,
    LemonModal,
    LemonSelect,
    LemonSnack,
} from '@posthog/lemon-ui'

import { FlagSelector } from 'lib/components/FlagSelector'
import { EventTriggerSelect } from 'lib/components/IngestionControls/triggers/EventTrigger'
import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { SESSION_REPLAY_MINIMUM_DURATION_OPTIONS, TeamMembershipLevel } from 'lib/constants'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { Since } from 'scenes/settings/environment/SessionRecordingSettings'

import {
    EventTriggerConfig,
    SessionRecordingTriggerGroup,
    TriggerPropertyFilter,
} from '~/lib/components/IngestionControls/types'

import { CreateFromLegacyModal } from './CreateFromLegacyModal'
import { replayTriggersV2Logic } from './replayTriggersV2Logic'
import { TriggerGroupCard } from './TriggerGroupCard'
import { triggerGroupFormLogic } from './triggerGroupFormLogic'
import {
    confirmDeleteTriggerGroup,
    propertyFiltersToTriggerFilters,
    SUPPORTED_OPERATORS,
    triggerFiltersToPropertyFilters,
    triggerGroupDisplayName,
    urlMatchesAnyPattern,
    withAddedEvents,
} from './triggerGroupHelpers'
import { TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS, TRIGGER_GROUPS_MIN_SDK_VERSION } from './triggerGroupSdkVersions'

export function TriggerGroupsEditor({ showLegacyMigration = true }: { showLegacyMigration?: boolean }): JSX.Element {
    const {
        triggerGroups,
        isAddingGroup,
        editingGroupId,
        deleteModalGroupId,
        showLegacyModal,
        previewLegacyGroups,
        _savingStateLoading,
        shouldShowMigrationBanner,
        hasLegacyTriggers,
    } = useValues(replayTriggersV2Logic)
    const {
        addTriggerGroup,
        updateTriggerGroup,
        deleteTriggerGroup,
        setIsAddingGroup,
        setEditingGroupId,
        setDeleteModalGroupId,
        showCreateFromLegacyModal,
        hideCreateFromLegacyModal,
        confirmCreateFromLegacy,
    } = useActions(replayTriggersV2Logic)

    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })

    const handleDeleteTriggerGroup = (id: string): void =>
        confirmDeleteTriggerGroup(triggerGroups, id, setDeleteModalGroupId, deleteTriggerGroup)

    return (
        <div className="space-y-4">
            <div className="flex items-center justify-between">
                <div className="flex items-center gap-2">
                    <LemonLabel className="text-base py-2">
                        Trigger groups
                        <Since
                            web={{ version: TRIGGER_GROUPS_MIN_SDK_VERSION }}
                            ios={{ version: TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS.ios }}
                            android={{ version: TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS.android }}
                            reactNative={{ version: TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS.reactNative }}
                            flutter={{ version: TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS.flutter }}
                        />
                    </LemonLabel>
                </div>
                {!isAddingGroup && !editingGroupId && (
                    <div className="flex gap-2">
                        {showLegacyMigration && hasLegacyTriggers && (
                            <LemonButton
                                type="secondary"
                                size="small"
                                onClick={showCreateFromLegacyModal}
                                disabledReason={restrictedReason}
                                data-attr="trigger-group-migrate-from-legacy"
                            >
                                Migrate from legacy recording conditions
                            </LemonButton>
                        )}
                        <LemonButton
                            type="primary"
                            icon={<IconPlus />}
                            size="small"
                            onClick={() => setIsAddingGroup(true)}
                            disabledReason={restrictedReason}
                            data-attr="trigger-group-add"
                        >
                            Add
                        </LemonButton>
                    </div>
                )}
            </div>

            <p className="text-xs text-muted">
                Configure custom recording triggers with individual sampling rates per group. Recording will start if
                any of the recording trigger groups match. Groups apply to web and mobile.
            </p>

            {showLegacyMigration && shouldShowMigrationBanner && (
                <LemonBanner type="info">
                    <strong>You're using legacy recording triggers</strong>
                    <p className="mt-1">
                        Trigger groups offer more flexibility, including individual sampling rates per group. Migrate
                        your existing configuration by clicking the migrate button above.
                    </p>
                </LemonBanner>
            )}

            {isAddingGroup && (
                <GroupForm
                    onSave={(group) => {
                        addTriggerGroup(group)
                    }}
                    onCancel={() => setIsAddingGroup(false)}
                />
            )}

            {triggerGroups.length === 0 && !isAddingGroup ? (
                <div className="border border-dashed rounded p-6 text-center text-muted">
                    <p>No trigger groups configured</p>
                    <p className="text-xs mt-2">
                        {hasLegacyTriggers
                            ? 'Recording falls back to your legacy conditions below.'
                            : 'Add a group to start recording based on specific conditions.'}
                    </p>
                </div>
            ) : (
                <div className="space-y-3">
                    {triggerGroups.map((group: SessionRecordingTriggerGroup, index: number) => (
                        <div key={group.id}>
                            {index > 0 && (
                                <div className="condition-set-separator my-2 py-0 text-center text-xs font-semibold text-muted">
                                    OR
                                </div>
                            )}
                            {editingGroupId === group.id ? (
                                <GroupForm
                                    group={group}
                                    onSave={(updatedGroup) => {
                                        updateTriggerGroup(updatedGroup.id, updatedGroup)
                                    }}
                                    onCancel={() => setEditingGroupId(null)}
                                />
                            ) : (
                                <TriggerGroupCard
                                    group={group}
                                    onEdit={() => setEditingGroupId(group.id)}
                                    onDelete={handleDeleteTriggerGroup}
                                />
                            )}
                        </div>
                    ))}
                </div>
            )}

            <CreateFromLegacyModal
                isOpen={showLegacyModal}
                onClose={hideCreateFromLegacyModal}
                onConfirm={confirmCreateFromLegacy}
                previewGroups={previewLegacyGroups}
                isCreating={_savingStateLoading}
            />

            <DeleteLastGroupModal
                isOpen={!!deleteModalGroupId}
                onClose={() => setDeleteModalGroupId(null)}
                onConfirm={() => {
                    if (deleteModalGroupId) {
                        deleteTriggerGroup(deleteModalGroupId)
                    }
                }}
                groupName={triggerGroupDisplayName(
                    triggerGroups.find((g) => g.id === deleteModalGroupId)?.name,
                    deleteModalGroupId
                )}
            />
        </div>
    )
}

interface GroupFormProps {
    group?: SessionRecordingTriggerGroup
    onSave: (group: SessionRecordingTriggerGroup) => void
    onCancel: () => void
}

function EventTriggerRow({
    event,
    isExpanded,
    onToggle,
    onRemove,
    onUpdateProperties,
}: {
    event: EventTriggerConfig
    isExpanded: boolean
    onToggle: () => void
    onRemove: () => void
    onUpdateProperties: (properties: TriggerPropertyFilter[]) => void
}): JSX.Element {
    const hasProperties = event.properties && event.properties.length > 0

    return (
        <div className="border rounded overflow-hidden">
            <div className="flex items-center gap-2 p-2 pl-3">
                <LemonButton
                    size="xsmall"
                    icon={<IconChevronDown className={`transition-transform ${isExpanded ? '' : '-rotate-90'}`} />}
                    onClick={onToggle}
                />
                <span className="flex-1 text-sm font-medium">{event.name}</span>
                {hasProperties && (
                    <span className="text-xs text-muted flex items-center gap-1">
                        <IconFilter className="w-3 h-3" />
                        {event.properties!.length} filter{event.properties!.length !== 1 ? 's' : ''}
                    </span>
                )}
                <LemonButton size="xsmall" status="danger" onClick={onRemove}>
                    Remove
                </LemonButton>
            </div>
            {isExpanded && (
                <div className="border-t p-3 bg-bg-3000">
                    <div className="text-xs font-medium text-muted mb-2 uppercase tracking-wide">
                        Per-event property filters
                    </div>
                    <div className="text-xs text-muted mb-2">
                        Only trigger on this event when these conditions are met.
                    </div>
                    <PropertyFilters
                        propertyFilters={triggerFiltersToPropertyFilters(event.properties || [])}
                        onChange={(filters) => onUpdateProperties(propertyFiltersToTriggerFilters(filters))}
                        pageKey={`trigger-event-${event.name}`}
                        taxonomicGroupTypes={[
                            TaxonomicFilterGroupType.EventProperties,
                            TaxonomicFilterGroupType.PersonProperties,
                        ]}
                        eventNames={[event.name]}
                        buttonText="Add property filter"
                        buttonSize="small"
                        operatorAllowlist={SUPPORTED_OPERATORS}
                    />
                </div>
            )}
        </div>
    )
}

function GroupForm({ group, onSave, onCancel }: GroupFormProps): JSX.Element {
    const logic = triggerGroupFormLogic({ group, onSave, onCancel })
    const { triggerGroup, isAddingUrl, newUrl, testUrl, isTriggerGroupSubmitting, expandedEvent } = useValues(logic)
    const {
        setTriggerGroupValue,
        setIsAddingUrl,
        setNewUrl,
        setTestUrl,
        addUrl,
        removeUrl,
        removeEvent,
        addFlag,
        removeFlag,
        setEventProperties,
        setExpandedEvent,
    } = useActions(logic)

    const handleAddEvent = (events: string[]): void => {
        setTriggerGroupValue('events', withAddedEvents(triggerGroup.events, events))
    }

    return (
        <Form
            logic={triggerGroupFormLogic}
            props={{ group, onSave, onCancel }}
            formKey="triggerGroup"
            enableFormOnSubmit
        >
            <div className="border rounded p-4 bg-surface-primary space-y-4">
                <LemonField name="name" label="Group name">
                    <LemonInput placeholder="e.g., Error Tracking, Feature Testing" fullWidth />
                </LemonField>

                <div className="flex gap-4">
                    <div className="flex-1">
                        <LemonField name="sampleRate" label="Sample rate (%)">
                            <LemonInput type="number" min={0} max={100} fullWidth />
                        </LemonField>
                    </div>

                    <div className="flex-1">
                        <LemonField
                            name="minDurationMs"
                            label="Minimum duration (seconds)"
                            help={`On React Native, this also needs @posthog/react-native-plugin ${TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS.reactNativePlugin} or later and a native rebuild. Older plugins ignore it.`}
                        >
                            <LemonSelect options={SESSION_REPLAY_MINIMUM_DURATION_OPTIONS} fullWidth />
                        </LemonField>
                    </div>
                </div>

                <LemonField name="matchType" label="Match type">
                    <LemonSelect
                        options={[
                            { value: 'any', label: 'ANY condition matches' },
                            { value: 'all', label: 'ALL conditions match' },
                        ]}
                        fullWidth
                    />
                </LemonField>

                <div className="border-t pt-3">
                    <h5 className="font-semibold mb-3">Conditions</h5>

                    {/* Events */}
                    <div className="mb-4">
                        <div className="flex items-center gap-2 justify-between mb-2">
                            <LemonLabel>Event triggers</LemonLabel>
                            <EventTriggerSelect
                                events={triggerGroup.events.map((e) => e.name)}
                                onChange={handleAddEvent}
                            />
                        </div>
                        {triggerGroup.events.length > 0 && (
                            <div className="space-y-2">
                                {triggerGroup.events.map((event) => (
                                    <EventTriggerRow
                                        key={event.name}
                                        event={event}
                                        isExpanded={expandedEvent === event.name}
                                        onToggle={() =>
                                            setExpandedEvent(expandedEvent === event.name ? null : event.name)
                                        }
                                        onRemove={() => removeEvent(event.name)}
                                        onUpdateProperties={(properties) => setEventProperties(event.name, properties)}
                                    />
                                ))}
                            </div>
                        )}
                    </div>

                    {/* URLs */}
                    <div className="mb-4">
                        <div className="flex items-center gap-2 justify-between mb-2">
                            <div>
                                <LemonLabel>URL or screen name patterns (regex)</LemonLabel>
                                <p className="text-xs text-muted mt-0.5 mb-0">
                                    Matches if the user visits a matching URL (web) or screen name (mobile) at any point
                                    during the session. For more control, use a <strong>$pageview</strong> (web) or{' '}
                                    <strong>$screen</strong> (mobile) event trigger with property filters.
                                </p>
                            </div>
                            <LemonButton
                                type="secondary"
                                size="small"
                                icon={<IconPlus />}
                                onClick={() => setIsAddingUrl(true)}
                            >
                                Add
                            </LemonButton>
                        </div>

                        {triggerGroup.urls.length > 0 && (
                            <div className="flex flex-wrap gap-2 mb-2">
                                {triggerGroup.urls.map((urlConfig) => (
                                    <LemonSnack key={urlConfig.url} onClose={() => removeUrl(urlConfig.url)}>
                                        {urlConfig.url}
                                    </LemonSnack>
                                ))}
                            </div>
                        )}

                        {isAddingUrl && (
                            <div className="border rounded p-3 bg-bg-3000 mb-2">
                                <LemonBanner type="info" className="text-sm mb-2">
                                    Patterns are wrapped in <code className="inline">^</code> and{' '}
                                    <code className="inline">$</code> and matched against the full URL, so a path on its
                                    own never matches. Write the full URL, e.g.{' '}
                                    <code className="inline">https://example.com/checkout.*</code>. On mobile, patterns
                                    match the full screen name, for example{' '}
                                    <code className="inline">CheckoutScreen.*</code>.
                                </LemonBanner>
                                <LemonLabel>Matching regex:</LemonLabel>
                                <div className="flex gap-2 mt-1">
                                    <LemonInput
                                        value={newUrl}
                                        onChange={setNewUrl}
                                        onPressEnter={() => addUrl(newUrl)}
                                        placeholder="e.g., https://example.com/checkout.*, ^https://example.com/page$"
                                        fullWidth
                                        autoFocus
                                    />
                                    <LemonButton type="secondary" onClick={() => setIsAddingUrl(false)}>
                                        Cancel
                                    </LemonButton>
                                    <LemonButton type="primary" onClick={() => addUrl(newUrl)}>
                                        Add
                                    </LemonButton>
                                </div>
                                {triggerGroup.urls.length > 0 && (
                                    <div className="mt-3 pt-3 border-t">
                                        <LemonLabel className="text-xs mb-1 block">
                                            Test a full URL or screen name against existing patterns:
                                        </LemonLabel>
                                        <LemonInput
                                            value={testUrl}
                                            onChange={setTestUrl}
                                            placeholder="e.g., https://example.com/checkout?step=2"
                                            fullWidth
                                            size="small"
                                        />
                                        {testUrl && (
                                            <div className="text-xs mt-1">
                                                {urlMatchesAnyPattern(triggerGroup.urls, testUrl) ? (
                                                    <span className="text-success">Matches at least one pattern</span>
                                                ) : (
                                                    <span className="text-danger">
                                                        Doesn't match any patterns. Patterns must match the whole URL
                                                        (web) or the whole screen name (mobile).
                                                    </span>
                                                )}
                                            </div>
                                        )}
                                    </div>
                                )}
                            </div>
                        )}
                    </div>

                    {/* Feature Flag */}
                    <div className="mb-4">
                        <div className="flex items-center gap-2 justify-between mb-2">
                            <LemonLabel>Feature flag</LemonLabel>
                            {!triggerGroup.flag && (
                                <FlagSelector value={undefined} onChange={addFlag} initialButtonLabel="Add flag" />
                            )}
                        </div>
                        {triggerGroup.flag && (
                            <div className="flex flex-wrap gap-2">
                                <LemonSnack onClose={removeFlag}>{triggerGroup.flag}</LemonSnack>
                            </div>
                        )}
                    </div>

                    {triggerGroup.events.length === 0 && triggerGroup.urls.length === 0 && !triggerGroup.flag && (
                        <p className="text-xs text-muted italic">
                            No conditions added yet. A trigger group will match all sessions if there are no conditions.
                        </p>
                    )}
                </div>

                <div className="flex justify-end gap-2 pt-2 border-t">
                    <LemonButton type="secondary" onClick={onCancel} data-attr="trigger-group-cancel">
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        htmlType="submit"
                        loading={isTriggerGroupSubmitting}
                        disabledReason={!triggerGroup.name.trim() ? 'Group name is required' : undefined}
                        data-attr="trigger-group-save"
                    >
                        Save
                    </LemonButton>
                </div>
            </div>
        </Form>
    )
}

interface DeleteLastGroupModalProps {
    isOpen: boolean
    onClose: () => void
    onConfirm: () => void
    groupName: string
}

function DeleteLastGroupModal({ isOpen, onClose, onConfirm, groupName }: DeleteLastGroupModalProps): JSX.Element {
    return (
        <LemonModal isOpen={isOpen} onClose={onClose} title="Delete last trigger group?">
            <div className="space-y-4">
                <p>
                    "{groupName}" is your only trigger group. Deleting it will replace it with a default group that{' '}
                    <strong>records all sessions</strong>, so your project keeps using trigger groups.
                </p>

                <p className="text-sm text-muted">
                    To record a subset of sessions instead, edit the group's conditions or sample rate rather than
                    deleting it. To stop recording entirely, disable session recording in General settings.
                </p>

                <div className="flex justify-end gap-2 pt-2 border-t">
                    <LemonButton type="secondary" onClick={onClose}>
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        status="danger"
                        onClick={onConfirm}
                        data-attr="trigger-group-delete-last-confirm"
                    >
                        Delete and record all sessions
                    </LemonButton>
                </div>
            </div>
        </LemonModal>
    )
}
