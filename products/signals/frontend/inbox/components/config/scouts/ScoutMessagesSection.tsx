import { useMountedLogic, useValues } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { IconPlus, IconTrash } from '@posthog/icons'
import {
    LemonButton,
    LemonCollapse,
    LemonInput,
    LemonSelect,
    LemonSwitch,
    LemonTag,
    LemonTextArea,
    Link,
} from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { SlackChannelPicker, SlackUserPicker } from 'lib/integrations/SlackIntegrationHelpers'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { objectsEqual } from 'lib/utils/objects'
import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import type {
    PatchedSignalScoutConfigUpdateApi as SignalScoutConfigUpdate,
    SignalScoutConfigApi as SignalScoutConfig,
    SignalScoutMessageRouteApi,
} from 'products/signals/frontend/generated/api.schemas'

import {
    EMPTY_SCOUT_MESSAGE_ROUTE,
    MAX_SCOUT_MESSAGE_ROUTE_KEY_LENGTH,
    MAX_SCOUT_MESSAGE_ROUTE_TARGETS,
    MAX_SCOUT_MESSAGE_ROUTE_WHEN_LENGTH,
    MAX_SCOUT_MESSAGE_ROUTES,
    normalizeScoutMessageRouteKey,
    scoutMessageCapError,
    scoutMessageDraftToRoute,
    type ScoutMessageRouteDraft,
    scoutMessageRouteError,
    scoutMessageRouteToDraft,
} from './scoutMessageRoutes'

interface MessagesDraft {
    routes: ScoutMessageRouteDraft[]
    /** Null uses the project default. */
    limit: number | null
}

interface SubmittedMessages {
    routes: SignalScoutMessageRouteApi[]
    limit: number | null
}

/**
 * Message routes and the daily message limit for one scout in its settings form: collapsed by
 * default, with the route count and the limit in the header.
 *
 * Saves on the button, like report actions. Each route's condition reaches the scout's run prompt,
 * so a half-typed condition must not become what the next run reads. The combine switch saves on its
 * own, since it changes only how sent messages are posted.
 *
 * Setting routes or the limit needs skill editor access on the server, so the controls are disabled
 * for anyone below that bar rather than left to fail on save.
 */
export function ScoutMessagesSection({
    config,
    onUpdate,
    updating = false,
    onUnsavedChange,
}: {
    config: SignalScoutConfig
    onUpdate: (configId: string, updates: SignalScoutConfigUpdate) => void
    updating?: boolean
    /** Called when the section gains or loses an unsaved edit, so a host modal can guard its backdrop. */
    onUnsavedChange?: (unsaved: boolean) => void
}): JSX.Element {
    useMountedLogic(integrationsLogic)
    const { slackIntegrations, integrationsLoading } = useValues(integrationsLogic)
    const integrations = slackIntegrations ?? []
    const workspacesLoading = integrationsLoading && slackIntegrations === undefined
    const savedSlack = config.output_destinations?.slack ?? null
    // Routes send through the Slack destination's workspace. With no destination saved, a project with
    // one workspace uses it, and a project with several picks one here.
    const [pickedIntegrationId, setPickedIntegrationId] = useState<number | null>(null)
    const routeIntegration = savedSlack
        ? integrations.find((integration) => integration.id === savedSlack.integration_id)
        : integrations.length === 1
          ? integrations[0]
          : integrations.find((integration) => integration.id === pickedIntegrationId)

    const storedRoutes = config.output_destinations?.messages
    const savedRoutes = useMemo(() => storedRoutes ?? [], [storedRoutes])
    const savedLimit = config.max_messages_per_day ?? null
    const [draft, setDraft] = useState<MessagesDraft | null>(null)
    // What the last save sent, held until the request settles. The draft clears only if the stored
    // config then matches it, so a refused save leaves the typed routes on screen to correct.
    const [submitted, setSubmitted] = useState<SubmittedMessages | null>(null)
    useEffect(() => {
        if (updating || !submitted) {
            return
        }
        if (objectsEqual(savedRoutes, submitted.routes) && savedLimit === submitted.limit) {
            setDraft(null)
        }
        setSubmitted(null)
    }, [updating, submitted, savedRoutes, savedLimit])

    const current: MessagesDraft = draft ?? { routes: savedRoutes.map(scoutMessageRouteToDraft), limit: savedLimit }
    const routesToSave = current.routes.map(scoutMessageDraftToRoute)
    const routesChanged = !objectsEqual(
        routesToSave,
        savedRoutes.map((route) => scoutMessageDraftToRoute(scoutMessageRouteToDraft(route)))
    )
    const limitChanged = current.limit !== savedLimit
    const unsaved = draft !== null && (routesChanged || limitChanged || submitted !== null)
    useEffect(() => {
        onUnsavedChange?.(unsaved)
        return () => onUnsavedChange?.(false)
    }, [unsaved, onUnsavedChange])

    const routeErrors = current.routes.map((route, index) =>
        scoutMessageRouteError(
            route,
            current.routes.filter((_, other) => other !== index).map((other) => other.key.trim())
        )
    )
    const capError = scoutMessageCapError(current.limit, config.message_cap_ceiling)
    const accessDisabledReason =
        getAccessControlDisabledReason(AccessControlResourceType.LlmSkill, AccessControlLevel.Editor) ?? undefined
    const disabledReason = accessDisabledReason ?? (updating ? 'Saving scout settings' : undefined)
    const saveDisabledReason =
        disabledReason ??
        routeErrors.find((error) => error !== null) ??
        capError ??
        (routesChanged && routesToSave.length > 0 && !routeIntegration
            ? 'Connect a Slack workspace to send messages'
            : undefined) ??
        (routesChanged || limitChanged ? undefined : 'No changes to save')

    const updateRoute = (index: number, changes: Partial<ScoutMessageRouteDraft>): void => {
        setDraft({
            ...current,
            routes: current.routes.map((route, other) => (other === index ? { ...route, ...changes } : route)),
        })
    }

    const save = (): void => {
        const updates: SignalScoutConfigUpdate = {}
        if (routesChanged) {
            // The update replaces the stored destinations, so the Slack destination, the inbox opt-out,
            // and any webhook ride along with the routes.
            const slack = savedSlack ?? (routeIntegration ? { integration_id: routeIntegration.id } : null)
            updates.output_destinations = {
                ...config.output_destinations,
                ...(slack ? { slack } : {}),
                messages: routesToSave,
            }
        }
        if (limitChanged) {
            updates.max_messages_per_day = current.limit
        }
        onUpdate(config.id, updates)
        setSubmitted({ routes: routesToSave, limit: current.limit })
    }

    const capText =
        config.message_cap === 0
            ? 'Sending off'
            : `Up to ${pluralize(config.message_cap, 'message')} a day${savedLimit === null ? ' (default)' : ''}`

    return (
        <div className="border-t border-primary pt-2">
            <LemonCollapse
                embedded
                size="small"
                panels={[
                    {
                        key: 'messages',
                        dataAttr: 'scout-messages',
                        header: (
                            <div className="flex min-w-0 flex-1 items-center justify-between gap-2">
                                <span className="shrink-0 text-xs text-default">Messages</span>
                                <div className="flex min-w-0 flex-wrap items-center justify-end gap-1">
                                    {savedRoutes.length > 0 ? (
                                        <>
                                            <LemonTag size="small" type={config.emit ? 'option' : 'muted'}>
                                                {pluralize(savedRoutes.length, 'route')}
                                            </LemonTag>
                                            <span className="text-[11.5px] text-muted">{capText}</span>
                                            {!config.emit && (
                                                <span className="text-[11.5px] text-muted">
                                                    Inactive during dry run
                                                </span>
                                            )}
                                        </>
                                    ) : (
                                        <span className="text-[11.5px] text-muted">Off</span>
                                    )}
                                </div>
                            </div>
                        ),
                        content: (
                            <div className="flex flex-col gap-2">
                                <p className="text-[11.5px] text-muted mb-0">
                                    Let this scout send a Slack message when a finding meets a condition you write. It
                                    stays quiet otherwise, and each message links to its report. Changes apply from the
                                    scout's next run.
                                </p>
                                {workspacesLoading ? (
                                    <span className="text-xs text-muted">Loading Slack workspaces…</span>
                                ) : integrations.length === 0 ? (
                                    <Link to={urls.settings('environment-integrations', 'integration-slack')}>
                                        Connect a Slack workspace
                                    </Link>
                                ) : savedSlack && !routeIntegration ? (
                                    <span className="text-[11.5px] text-danger">
                                        The Slack workspace these routes send through is disconnected. Pick a new one in
                                        Slack destination above.
                                    </span>
                                ) : !savedSlack && integrations.length > 1 ? (
                                    <LemonSelect
                                        size="small"
                                        value={routeIntegration?.id ?? null}
                                        options={integrations.map((integration) => ({
                                            value: integration.id,
                                            label: integration.display_name || `Slack workspace ${integration.id}`,
                                        }))}
                                        onChange={setPickedIntegrationId}
                                        placeholder="Select workspace"
                                        disabledReason={disabledReason}
                                        className="max-w-md"
                                    />
                                ) : null}
                                {current.routes.map((route, index) => {
                                    const error = routeErrors[index]
                                    const touched = !objectsEqual(route, EMPTY_SCOUT_MESSAGE_ROUTE)
                                    return (
                                        <div
                                            key={index}
                                            className="flex flex-col gap-2 rounded border border-primary p-2"
                                            data-attr="scout-message-route"
                                        >
                                            <span className="text-[11.5px] text-muted">Route name</span>
                                            <div className="flex items-center gap-2">
                                                <LemonInput
                                                    size="small"
                                                    className="flex-1 min-w-0 font-mono"
                                                    value={route.key}
                                                    placeholder="outside-team-change"
                                                    maxLength={MAX_SCOUT_MESSAGE_ROUTE_KEY_LENGTH}
                                                    disabledReason={disabledReason}
                                                    onChange={(value) =>
                                                        updateRoute(index, {
                                                            key: normalizeScoutMessageRouteKey(value),
                                                        })
                                                    }
                                                    aria-label="Route name"
                                                />
                                                <LemonButton
                                                    size="small"
                                                    icon={<IconTrash />}
                                                    tooltip="Remove route"
                                                    disabledReason={disabledReason}
                                                    onClick={() =>
                                                        setDraft({
                                                            ...current,
                                                            routes: current.routes.filter(
                                                                (_, other) => other !== index
                                                            ),
                                                        })
                                                    }
                                                    aria-label="Remove route"
                                                    data-attr="scout-message-route-remove"
                                                />
                                            </div>
                                            <span className="text-[11.5px] text-muted">Send a message when</span>
                                            <LemonTextArea
                                                value={route.when}
                                                placeholder="A pull request from outside the team changes the billing code"
                                                maxLength={MAX_SCOUT_MESSAGE_ROUTE_WHEN_LENGTH}
                                                minRows={2}
                                                disabled={disabledReason !== undefined}
                                                onChange={(value) => updateRoute(index, { when: value })}
                                                aria-label="Send a message when"
                                            />
                                            {routeIntegration ? (
                                                <>
                                                    <span className="text-[11.5px] text-muted">Channels</span>
                                                    <SlackChannelPicker
                                                        mode="multiple"
                                                        integration={routeIntegration}
                                                        value={route.channels}
                                                        onChange={(channels) => updateRoute(index, { channels })}
                                                        disabled={disabledReason !== undefined}
                                                    />
                                                    <span className="text-[11.5px] text-muted">
                                                        People, each sent a direct message
                                                    </span>
                                                    <SlackUserPicker
                                                        integration={routeIntegration}
                                                        values={route.users}
                                                        onChange={(users) => updateRoute(index, { users })}
                                                        disabled={disabledReason !== undefined}
                                                        maxUsers={Math.max(
                                                            MAX_SCOUT_MESSAGE_ROUTE_TARGETS - route.channels.length,
                                                            0
                                                        )}
                                                    />
                                                </>
                                            ) : (
                                                <span className="text-[11.5px] text-muted">
                                                    {pluralize(route.channels.length, 'channel')} and{' '}
                                                    {pluralize(route.users.length, 'person', 'people')}
                                                </span>
                                            )}
                                            {touched && error ? (
                                                <span className="text-[11.5px] text-danger">{error}</span>
                                            ) : null}
                                        </div>
                                    )
                                })}
                                <div>
                                    <LemonButton
                                        size="small"
                                        type="secondary"
                                        icon={<IconPlus />}
                                        disabledReason={
                                            disabledReason ??
                                            (current.routes.length >= MAX_SCOUT_MESSAGE_ROUTES
                                                ? `A scout can have up to ${MAX_SCOUT_MESSAGE_ROUTES} routes`
                                                : undefined)
                                        }
                                        onClick={() =>
                                            setDraft({
                                                ...current,
                                                routes: [...current.routes, { ...EMPTY_SCOUT_MESSAGE_ROUTE }],
                                            })
                                        }
                                        data-attr="scout-messages-add-route"
                                    >
                                        Add route
                                    </LemonButton>
                                </div>
                                <div className="flex items-start justify-between gap-3">
                                    <div className="flex min-w-0 flex-col">
                                        <span className="text-xs text-default">Daily limit</span>
                                        <span className="text-[11.5px] text-muted">
                                            Most messages this scout can send in 24 hours, up to{' '}
                                            {config.message_cap_ceiling}. Leave it empty to use the project default of{' '}
                                            {config.message_cap_default}. Set 0 to stop sending and keep the routes.
                                        </span>
                                        {current.limit !== null ? (
                                            <Link
                                                className="text-[11.5px]"
                                                onClick={() => setDraft({ ...current, limit: null })}
                                                disabledReason={disabledReason}
                                                data-attr="scout-messages-use-default-limit"
                                            >
                                                Use the project default
                                            </Link>
                                        ) : null}
                                    </div>
                                    <LemonInput
                                        type="number"
                                        min={0}
                                        max={config.message_cap_ceiling}
                                        step={1}
                                        size="small"
                                        className="w-28 shrink-0"
                                        value={current.limit ?? undefined}
                                        placeholder={`Default (${config.message_cap_default})`}
                                        status={capError ? 'danger' : 'default'}
                                        disabledReason={disabledReason}
                                        onChange={(value) => setDraft({ ...current, limit: value ?? null })}
                                        aria-label="Daily message limit"
                                    />
                                </div>
                                <div className="flex items-start justify-between gap-3">
                                    <div className="flex min-w-0 flex-col">
                                        <span className="text-xs text-default">Combine messages to the same place</span>
                                        <span className="text-[11.5px] text-muted">
                                            When a run sends more than one message to the same channel or person, send
                                            them as one message. Each one still counts toward the daily limit.
                                        </span>
                                    </div>
                                    <LemonSwitch
                                        size="small"
                                        className="shrink-0"
                                        checked={config.combine_messages !== false}
                                        onChange={(checked) => onUpdate(config.id, { combine_messages: checked })}
                                        disabledReason={updating ? 'Saving scout settings' : undefined}
                                        aria-label="Combine messages to the same place"
                                        data-attr="scout-messages-combine"
                                    />
                                </div>
                                <div className="flex justify-end">
                                    <LemonButton
                                        size="small"
                                        type="secondary"
                                        loading={updating && submitted !== null}
                                        disabledReason={saveDisabledReason}
                                        onClick={save}
                                        data-attr="scout-messages-save"
                                    >
                                        Save messages
                                    </LemonButton>
                                </div>
                            </div>
                        ),
                    },
                ]}
            />
        </div>
    )
}
