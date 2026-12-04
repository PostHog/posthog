import { useMountedLogic, useValues } from 'kea'
import { useState } from 'react'

import { IconChevronRight, IconServer } from '@posthog/icons'
import { LemonCollapse, LemonSwitch, LemonTag, Link, Spinner } from '@posthog/lemon-ui'
import { ServerIcon } from '@posthog/products-mcp-store/frontend/scene/icons'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { agentServerConnectionIssue } from 'products/mcp_store/frontend/gateway/agentServerUtils'
import type { MCPServiceAccountServerApi } from 'products/mcp_store/frontend/generated/api.schemas'

import { scoutMcpServersLogic } from '../../../logics/scoutMcpServersLogic'
import { ScoutMcpServersSummary } from './ScoutMcpServersSummary'

/** Rows shown before the list collapses behind "See more". */
const MAX_VISIBLE_SERVERS = 2

interface ScoutMcpServersPickerProps {
    /** Gateway server ids selected for this scout (`mcp_gateway_server_ids`). */
    selectedServerIds: string[]
    onChange: (serverIds: string[]) => void
    /** Compact rows matching the inline scout settings form; the default suits the create dialog. */
    compact?: boolean
    disabledReason?: string
}

/**
 * Per-scout selection among the MCP servers members shared to the whole team, persisted as the
 * scout config's `mcp_gateway_server_ids`. Scouts are a team resource, so only team shares can be
 * selected: the selection is the same for every viewer, and matches exactly what the run mounts.
 * A saved id with no team share and the viewer's "Only me" shares show as rows that say why the
 * run does not mount them. Sharing a connection to the team happens on the MCP gateway page, not here.
 */
export function ScoutMcpServersPicker(props: ScoutMcpServersPickerProps): JSX.Element | null {
    const { featureFlags } = useValues(featureFlagLogic)
    if (!featureFlags[FEATURE_FLAGS.MCP_GATEWAY]) {
        return null
    }
    return props.compact ? <CompactPicker {...props} /> : <FullPicker {...props} />
}

/**
 * `team`: a team share the run mounts. `notShared`: a saved id with no team share, which the run
 * skips. `onlyMe`: the viewer's "Only me" share, which a scout run never mounts.
 */
type ServerAvailability = 'team' | 'notShared' | 'onlyMe'

interface ServerRow {
    id: string
    name: string
    availability: ServerAvailability
    /** Null for a saved id the scout account has no grant for, so nothing describes it. */
    server: MCPServiceAccountServerApi | null
}

interface PickerState {
    hiddenCount: number
    initialLoading: boolean
    /** The saved servers, unavailable ones first, for the collapsed header. */
    selectedRows: ServerRow[]
    selectDisabledReason: string | undefined
    showAll: boolean
    setShowAll: (showAll: boolean) => void
    toggleServer: (serverId: string, selected: boolean) => void
    visibleRows: ServerRow[]
}

function serverRow(server: MCPServiceAccountServerApi, availability: ServerAvailability): ServerRow {
    return { id: server.id, name: server.name, availability, server }
}

function usePickerState({ selectedServerIds, onChange, disabledReason }: ScoutMcpServersPickerProps): PickerState {
    const [showAll, setShowAll] = useState(false)
    const { scoutAccount, scoutServers, scoutServersLoading, teamScoutServers, personalScoutServers } =
        useValues(scoutMcpServersLogic)

    const initialLoading = scoutServersLoading && scoutAccount === null
    const teamServerIds = new Set(teamScoutServers.map((server) => server.id))
    // Without an answer from the lookup, no saved id can be called unshared.
    const notSharedRows: ServerRow[] =
        scoutAccount === null
            ? []
            : [...new Set(selectedServerIds)]
                  .filter((id) => !teamServerIds.has(id))
                  .map((id) => {
                      const grant = scoutServers.find((server) => server.id === id)
                      return grant
                          ? serverRow(grant, 'notShared')
                          : { id, name: 'Unknown MCP server', availability: 'notShared', server: null }
                  })
    const notSharedIds = new Set(notSharedRows.map((row) => row.id))
    const rows = [
        ...notSharedRows,
        ...teamScoutServers.map((server) => serverRow(server, 'team')),
        ...personalScoutServers
            .filter((server) => !notSharedIds.has(server.id))
            .map((server) => serverRow(server, 'onlyMe')),
    ]
    const visibleRows = showAll ? rows : rows.slice(0, MAX_VISIBLE_SERVERS)
    const toggleServer = (serverId: string, selected: boolean): void => {
        onChange(selected ? [...selectedServerIds, serverId] : selectedServerIds.filter((id) => id !== serverId))
    }
    return {
        hiddenCount: rows.length - visibleRows.length,
        initialLoading,
        selectedRows: rows.filter((row) => row.availability !== 'onlyMe' && selectedServerIds.includes(row.id)),
        selectDisabledReason:
            disabledReason ??
            (scoutAccount === null && !scoutServersLoading ? 'Scout MCP access is unavailable' : undefined),
        showAll,
        setShowAll,
        toggleServer,
        visibleRows,
    }
}

function SelectSwitch({
    row,
    size,
    state,
    selectedServerIds,
}: {
    row: ServerRow
    size?: 'small'
    state: PickerState
    selectedServerIds: string[]
}): JSX.Element {
    return (
        <LemonSwitch
            size={size}
            checked={selectedServerIds.includes(row.id)}
            // A saved server without a team share can still be switched off, but not back on.
            disabledReason={
                row.availability === 'onlyMe'
                    ? 'Share this server with everyone in this project to use it in a scout'
                    : state.selectDisabledReason
            }
            onChange={(checked) => state.toggleServer(row.id, checked)}
            aria-label={`Let this scout use ${row.name}`}
        />
    )
}

function AvailabilityTag({ row }: { row: ServerRow }): JSX.Element | null {
    if (row.availability === 'notShared') {
        return (
            <LemonTag type="warning" size="small">
                Not shared with the team
            </LemonTag>
        )
    }
    if (row.availability === 'onlyMe') {
        return (
            <LemonTag type="muted" size="small">
                Only me
            </LemonTag>
        )
    }
    const issue = row.server ? agentServerConnectionIssue(row.server) : null
    return issue ? (
        <LemonTag type={issue.tagType} size="small">
            {issue.label}
        </LemonTag>
    ) : null
}

/** Why a row cannot back a scout run, and where to change that. Null for a team share. */
function UnavailableReason({ row, className }: { row: ServerRow; className: string }): JSX.Element | null {
    if (row.availability === 'team') {
        return null
    }
    return (
        <div className={className}>
            Scouts use a server only when it is shared with everyone in this project.{' '}
            <Link to={row.server ? urls.mcpGatewayServer(row.id) : urls.mcpGateway()} target="_blank">
                Manage sharing
            </Link>
        </div>
    )
}

function FullPicker(props: ScoutMcpServersPickerProps): JSX.Element {
    useMountedLogic(scoutMcpServersLogic)
    const { scoutAccount } = useValues(scoutMcpServersLogic)
    const state = usePickerState(props)

    let body: JSX.Element
    if (state.initialLoading) {
        body = (
            <div className="flex items-center gap-2 rounded border border-dashed px-3 py-4 text-sm text-secondary">
                <Spinner /> Loading MCP servers...
            </div>
        )
    } else if (state.visibleRows.length === 0) {
        body = (
            <div className="flex items-start gap-3 rounded border border-dashed px-3 py-3">
                <IconServer className="size-5 shrink-0 mt-0.5 text-secondary" />
                <div className="min-w-0">
                    <div className="font-medium text-sm text-default">No MCP servers shared with the team yet</div>
                    <p className="text-xs text-secondary mt-0.5 mb-0">
                        <Link to={urls.mcpGateway()} target="_blank">
                            Share an MCP server with the team
                        </Link>{' '}
                        to give scouts external tools.
                    </p>
                </div>
            </div>
        )
    } else {
        body = (
            <div className="rounded border bg-bg-light overflow-hidden">
                <div className="divide-y">
                    {state.visibleRows.map((row) => (
                        <div key={row.id} className="flex items-center gap-3 px-3 py-2.5">
                            <ServerIcon iconDomain={row.server?.icon_domain ?? ''} size={28} />
                            <div className="min-w-0 flex-1">
                                <div className="font-medium text-sm text-default truncate">{row.name}</div>
                                {row.availability === 'team' && row.server?.description && (
                                    <div className="text-xs text-secondary truncate">{row.server.description}</div>
                                )}
                                <UnavailableReason row={row} className="text-xs text-secondary" />
                            </div>
                            <AvailabilityTag row={row} />
                            <SelectSwitch row={row} state={state} selectedServerIds={props.selectedServerIds} />
                        </div>
                    ))}
                </div>
                {!state.showAll && state.hiddenCount > 0 && (
                    <button
                        type="button"
                        onClick={() => state.setShowAll(true)}
                        className="w-full border-t border-primary px-3 py-2 text-left text-xs text-secondary transition-colors hover:bg-bg-3000 hover:text-default"
                    >
                        See {state.hiddenCount} more
                    </button>
                )}
                {scoutAccount?.status === 'paused' && (
                    <div className="border-t border-primary px-3 py-2 text-xs text-secondary">
                        Scout MCP access is paused.
                    </div>
                )}
                <Link
                    to={urls.mcpGateway()}
                    target="_blank"
                    className="group flex items-center justify-between gap-3 border-t border-primary px-3 py-2 text-xs no-underline transition-colors hover:bg-bg-3000"
                >
                    <span className="text-secondary group-hover:text-default">Share more MCP servers</span>
                    <IconChevronRight className="size-4 shrink-0 text-muted transition-colors group-hover:text-default" />
                </Link>
            </div>
        )
    }

    return (
        <div className="flex flex-col gap-3 border-t border-primary pt-4">
            <div className="flex flex-col gap-0.5">
                <span className="font-medium text-sm">MCP servers</span>
                <p className="text-xs text-secondary mb-0">
                    Choose which of the team's shared MCP servers this scout can use.
                </p>
            </div>
            {body}
        </div>
    )
}

/**
 * The settings-form variant: collapsed by default, with the servers this scout may use in the
 * header, so a scout that uses none costs one line.
 */
function CompactPicker(props: ScoutMcpServersPickerProps): JSX.Element {
    useMountedLogic(scoutMcpServersLogic)
    const { scoutAccount } = useValues(scoutMcpServersLogic)
    const state = usePickerState(props)

    const body = (
        <div className="flex flex-col gap-2">
            <span className="text-[11.5px] text-muted">
                Choose which of the team's shared MCP servers this scout can use.{' '}
                <Link to={urls.mcpGateway()} target="_blank">
                    Manage MCP servers
                </Link>
            </span>
            {state.initialLoading ? (
                <span className="flex items-center gap-2 text-[11.5px] text-muted">
                    <Spinner /> Loading MCP servers...
                </span>
            ) : state.visibleRows.length === 0 ? (
                <span className="text-[11.5px] text-muted">
                    <Link to={urls.mcpGateway()} target="_blank">
                        Share an MCP server with the team
                    </Link>{' '}
                    to give scouts external tools.
                </span>
            ) : (
                <div className="flex flex-col gap-1.5">
                    {state.visibleRows.map((row) => (
                        <div key={row.id} className="flex flex-col gap-0.5">
                            <div className="flex items-center gap-2">
                                <ServerIcon iconDomain={row.server?.icon_domain ?? ''} size={20} />
                                <span className="min-w-0 flex-1 truncate text-xs text-default">{row.name}</span>
                                {row.availability !== 'team' && <AvailabilityTag row={row} />}
                                <SelectSwitch
                                    row={row}
                                    size="small"
                                    state={state}
                                    selectedServerIds={props.selectedServerIds}
                                />
                            </div>
                            <UnavailableReason row={row} className="pl-7 text-[11.5px] text-muted" />
                        </div>
                    ))}
                    {!state.showAll && state.hiddenCount > 0 && (
                        <button
                            type="button"
                            onClick={() => state.setShowAll(true)}
                            className="w-fit text-left text-[11.5px] text-muted transition-colors hover:text-default"
                        >
                            See {state.hiddenCount} more
                        </button>
                    )}
                </div>
            )}
        </div>
    )

    return (
        <div className="border-t border-primary pt-2">
            <LemonCollapse
                embedded
                size="small"
                panels={[
                    {
                        key: 'mcp-servers',
                        dataAttr: 'scout-mcp-servers',
                        header: (
                            <div className="flex flex-1 items-center justify-between gap-2">
                                <span className="text-xs text-default">MCP servers</span>
                                <div className="flex flex-wrap items-center gap-1">
                                    <ScoutMcpServersSummary
                                        loading={state.initialLoading}
                                        resolved={scoutAccount !== null}
                                        selectedServers={state.selectedRows.map((row) => ({
                                            id: row.id,
                                            name: row.name,
                                            unavailable: row.availability !== 'team',
                                        }))}
                                    />
                                </div>
                            </div>
                        ),
                        content: body,
                    },
                ]}
            />
        </div>
    )
}
