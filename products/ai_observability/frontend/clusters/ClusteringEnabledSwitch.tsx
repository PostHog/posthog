import { useActions, useValues } from 'kea'

import { LemonSwitch } from '@posthog/lemon-ui'
import { Switch } from '@posthog/quill'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { clusteringConfigLogic } from './clusteringConfigLogic'

export function ClusteringEnabledSwitch(): JSX.Element {
    const quillSurface = useQuillSurface()
    const { config, configLoading, dataProcessingAccepted, dataProcessingApprovalDisabledReason } =
        useValues(clusteringConfigLogic)
    const { setEnabled } = useActions(clusteringConfigLogic)
    const label = config.enabled ? 'Patterns enabled' : 'Patterns disabled'
    const tooltip = 'Patterns runs daily. Turning this off stops future runs and keeps existing results.'

    const disabledReason = !config.enabled && !dataProcessingAccepted ? dataProcessingApprovalDisabledReason : undefined

    return (
        <AccessControlAction
            resourceType={AccessControlResourceType.AiObservabilityClusters}
            minAccessLevel={AccessControlLevel.Editor}
        >
            {quillSurface ? (
                <Switch
                    size="sm"
                    aria-label={label}
                    checked={config.enabled}
                    disabled={configLoading || undefined}
                    disabledReason={disabledReason}
                    onCheckedChange={setEnabled}
                    title={tooltip}
                    data-attr="clusters-enabled-switch"
                >
                    {label}
                </Switch>
            ) : (
                <LemonSwitch
                    size="xsmall"
                    checked={config.enabled}
                    onChange={setEnabled}
                    loading={configLoading}
                    disabledReason={disabledReason}
                    label={label}
                    tooltip={tooltip}
                    data-attr="clusters-enabled-switch"
                />
            )}
        </AccessControlAction>
    )
}
