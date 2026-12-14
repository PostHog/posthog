import { useValues } from 'kea'
import posthog from 'posthog-js'
import { useCallback, useEffect, useRef, useState } from 'react'

import { teamLogic } from 'scenes/teamLogic'

import { DashboardType, HogFunctionType, InsightModel } from '~/types'

import { alertsList } from 'products/alerts/frontend/generated/api'
import { buildAlertFilterConfig } from 'products/alerts/frontend/logic/alertNotifications'
import { AlertType } from 'products/alerts/frontend/types'
import { membersList, rolesList } from 'products/platform_features/frontend/generated/api'

import api from '../../api'
import { AccessControlExportResult, AccessControlRule, generateAccessControlHCL } from './accessControlHclExporter'
import { DashboardExportResult, generateDashboardHCL } from './dashboardHclExporter'
import { InsightExportResult, generateInsightHCL } from './insightHclExporter'
import { terraformPrompt } from './terraformPrompt'

export type TerraformExportResult = DashboardExportResult | InsightExportResult | AccessControlExportResult

export type TerraformExportResource =
    | { type: 'insight'; data: Partial<InsightModel> }
    | { type: 'dashboard'; data: DashboardType }
    | { type: 'access_control'; data: { projectId: number; projectName: string; organizationId: string } }

export interface TerraformExportState {
    loading: boolean
    error: string | null
    result: TerraformExportResult | null
    prompt?: string
}

async function fetchAlertsForInsights(
    projectId: number,
    insights: Partial<InsightModel>[]
): Promise<Map<number, AlertType[]>> {
    const alertsByInsightId = new Map<number, AlertType[]>()
    const insightIds = new Set(insights.flatMap(({ id }) => (id ? [id] : [])))
    const alertPromises = Array.from(insightIds, async (insightId) => {
        try {
            const alerts = await fetchAllPages((offset) =>
                alertsList(String(projectId), { insight_id: insightId, offset })
            )
            // The read serializer expands insight and subscribed_users into objects. AlertApi describes their write IDs.
            return { insightId, alerts: alerts as unknown as AlertType[] }
        } catch (e) {
            posthog.captureException(e instanceof Error ? e : new Error(String(e)), {
                extra: { context: 'TerraformExporter', operation: 'fetchAlertsForInsights', insightId },
            })
            return { insightId, alerts: [] }
        }
    })

    const results = await Promise.all(alertPromises)
    for (const { insightId, alerts } of results) {
        if (alerts.length > 0) {
            alertsByInsightId.set(insightId, alerts)
        }
    }

    return alertsByInsightId
}

async function fetchHogFunctionsForAlerts(alerts: AlertType[]): Promise<Map<string, HogFunctionType[]>> {
    const hogFunctionsByAlertId = new Map<string, HogFunctionType[]>()

    const hogFunctionPromises = alerts.map(async (alert) => {
        try {
            const response = await api.hogFunctions.list({
                filter_groups: [buildAlertFilterConfig(alert.id)],
                types: ['internal_destination'],
                full: true,
            })
            return { alertId: alert.id, hogFunctions: response.results }
        } catch (e) {
            posthog.captureException(e instanceof Error ? e : new Error(String(e)), {
                extra: { context: 'TerraformExporter', operation: 'fetchHogFunctionsForAlerts', alertId: alert.id },
            })
            return { alertId: alert.id, hogFunctions: [] }
        }
    })

    const results = await Promise.all(hogFunctionPromises)
    for (const { alertId, hogFunctions } of results) {
        if (hogFunctions.length > 0) {
            hogFunctionsByAlertId.set(alertId, hogFunctions)
        }
    }

    return hogFunctionsByAlertId
}

async function fetchAllPages<T>(
    fetchPage: (offset: number) => Promise<{ results: T[]; next?: string | null }>
): Promise<T[]> {
    const all: T[] = []
    for (;;) {
        const page = await fetchPage(all.length)
        all.push(...page.results)
        if (!page.next || page.results.length === 0) {
            return all
        }
    }
}

async function exportAccessControl({
    projectId,
    organizationId,
}: {
    projectId: number
    organizationId: string
}): Promise<AccessControlExportResult> {
    const [projectResponse, resourceResponse, roles, members] = await Promise.all([
        // nosemgrep: prefer-codegen-api -- the access control endpoints are excluded from the OpenAPI schema
        api.get<{ access_controls: AccessControlRule[] }>(`api/projects/${projectId}/access_controls`),
        // nosemgrep: prefer-codegen-api -- the access control endpoints are excluded from the OpenAPI schema
        api.get<{ access_controls: AccessControlRule[] }>(`api/projects/${projectId}/resource_access_controls`),
        fetchAllPages((offset) => rolesList(organizationId, { offset })),
        fetchAllPages((offset) => membersList(organizationId, { offset })),
    ])

    return generateAccessControlHCL({
        projectId,
        organizationId,
        projectRules: projectResponse.access_controls,
        resourceRules: resourceResponse.access_controls,
        roles,
        members,
    })
}

export function useTerraformDownload(result: TerraformExportResult | null, baseName: string): () => void {
    return useCallback(() => {
        if (!result) {
            return
        }

        const filename = `${baseName}.tf`
        const blob = new Blob([result.hcl], { type: 'text/plain' })
        const url = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = filename
        document.body.appendChild(a)
        a.click()
        document.body.removeChild(a)
        URL.revokeObjectURL(url)
    }, [result, baseName])
}

function exportErrorMessage(error: unknown, resource: TerraformExportResource, prompt?: string): string {
    const message = error instanceof Error ? error.message : String(error)
    if (!prompt || resource.type === 'access_control') {
        return message
    }

    const name = resource.data.name || `unnamed ${resource.type}`
    const id = resource.data.id || (resource.type === 'insight' && resource.data.short_id) || 'unknown'
    return `Failed to generate HCL for ${resource.type} "${name}" (${id}): ${message}`
}

export function useTerraformExport(resource: TerraformExportResource, isOpen: boolean): TerraformExportState {
    const { currentTeamId } = useValues(teamLogic)
    const [state, setState] = useState<TerraformExportState>({ loading: true, error: null, result: null })
    const resourceId = resource.type === 'access_control' ? resource.data.projectId : resource.data.id
    const resourceRef = useRef(resource)
    useEffect(() => {
        resourceRef.current = resource
    }, [resource])

    useEffect(() => {
        if (!isOpen) {
            return
        }
        if (!currentTeamId) {
            setState({ loading: false, error: 'No project selected', result: null })
            return
        }

        // The scenes rebuild the resource prop on each render. Both formats use one snapshot per open.
        const snapshot = resourceRef.current
        let cancelled = false
        setState({ loading: true, error: null, result: null })
        posthog.capture('terraform export opened', { resource_type: snapshot.type })

        const load = async (): Promise<void> => {
            let prompt: string | undefined
            try {
                if (snapshot.type === 'access_control') {
                    const result = await exportAccessControl(snapshot.data)
                    if (!cancelled) {
                        setState({ loading: false, error: null, result })
                    }
                    return
                }

                const insights =
                    snapshot.type === 'dashboard'
                        ? snapshot.data.tiles.flatMap((tile) => (!tile.deleted && tile.insight ? [tile.insight] : []))
                        : []
                const alertsByInsightId = await fetchAlertsForInsights(
                    currentTeamId,
                    snapshot.type === 'dashboard' ? insights : [snapshot.data]
                )
                if (cancelled) {
                    return
                }
                const alerts = Array.from(alertsByInsightId.values()).flat()
                const hogFunctionsByAlertId = await fetchHogFunctionsForAlerts(alerts)
                if (cancelled) {
                    return
                }

                prompt = terraformPrompt(snapshot, currentTeamId, alertsByInsightId, hogFunctionsByAlertId)
                const options = { projectId: currentTeamId, hogFunctionsByAlertId }
                const result =
                    snapshot.type === 'dashboard'
                        ? generateDashboardHCL(snapshot.data, { ...options, insights, alertsByInsightId })
                        : generateInsightHCL(snapshot.data, { ...options, alerts })
                setState({ loading: false, error: null, result, prompt })
            } catch (e) {
                if (cancelled) {
                    return
                }
                const message = exportErrorMessage(e, snapshot, prompt)
                posthog.captureException(new Error(message), {
                    extra: { context: 'TerraformExporter', resourceType: snapshot.type, resourceId },
                })
                setState({ loading: false, error: message, result: null, prompt })
            }
        }

        void load()
        return () => {
            cancelled = true
        }
    }, [isOpen, currentTeamId, resource.type, resourceId])

    return state
}
