import { useActions, useValues } from 'kea'

import { IconPlus } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSelect, LemonTag } from '@posthog/lemon-ui'

import type { CustomInputRendererProps } from 'lib/components/CyclotronJob/customInputRenderers'
import { CloudEnvironmentModal } from 'scenes/settings/environment/CloudEnvironmentModal'
import { NETWORK_ACCESS_COPY, networkAccessLabel } from 'scenes/settings/environment/cloudEnvironmentNetworkAccess'
import { cloudEnvironmentsLogic } from 'scenes/settings/environment/cloudEnvironmentsLogic'

import {
    type SandboxEnvironmentDTOApi,
    SandboxEnvironmentNetworkAccessLevelEnumApi,
} from 'products/tasks/frontend/generated/api.schemas'

function describeDomains(environment: SandboxEnvironmentDTOApi): string {
    if (environment.network_access_level === SandboxEnvironmentNetworkAccessLevelEnumApi.Full) {
        return 'Any website'
    }
    const domains = environment.effective_domains ?? environment.allowed_domains ?? []
    return domains.length > 0 ? domains.join(', ') : 'PostHog only'
}

function OptionLabel({ title, tag, detail }: { title: string; tag: string; detail: string }): JSX.Element {
    return (
        <div className="min-w-0 py-0.5">
            <div className="flex items-center gap-1.5">
                <span className="font-medium">{title}</span>
                <LemonTag size="small">{tag}</LemonTag>
            </div>
            <div className="text-xs text-secondary truncate max-w-md">{detail}</div>
        </div>
    )
}

/**
 * The "Create AI task" step's network access, saved as the id of a cloud environment shared with
 * the whole project. Empty keeps the workflow profile's trusted allowlist. A workflow is edited by
 * the whole team, so private environments are not offered: the run could not use them anyway.
 */
export default function CyclotronJobInputTaskSandboxEnvironment({
    value,
    onChange,
}: CustomInputRendererProps): JSX.Element {
    const { environments, environmentsLoading, environmentsFailed } = useValues(cloudEnvironmentsLogic)
    const { startNewEnvironment, updateDraft } = useActions(cloudEnvironmentsLogic)

    // Mirrors validate_sandbox_environment: the step picks network access, never secrets.
    const shared = (environments ?? []).filter(
        (environment) => !environment.private && !environment.internal && !environment.has_environment_variables
    )
    const selected = shared.find((environment) => environment.id === value)
    const missing = typeof value === 'string' && value !== '' && environments !== null && !selected

    return (
        <div className="flex flex-col gap-2">
            <LemonSelect<string | null>
                fullWidth
                loading={environmentsLoading}
                // The saved id stays the control value even when it no longer resolves, so picking
                // Trusted sources still registers as a change and clears it.
                value={typeof value === 'string' && value !== '' ? value : null}
                renderButtonContent={(leaf) =>
                    leaf?.label ??
                    (environmentsFailed
                        ? 'Saved cloud environment'
                        : environments === null
                          ? 'Loading...'
                          : 'Environment no longer available')
                }
                // Undefined drops the value from the saved inputs; the API refuses a null input value.
                onChange={(newValue) => onChange(newValue ?? undefined)}
                options={[
                    {
                        options: [
                            {
                                value: null,
                                label: 'Trusted sources',
                                labelInMenu: (
                                    <OptionLabel
                                        title="Trusted sources"
                                        tag="Default"
                                        detail={NETWORK_ACCESS_COPY.trusted.description}
                                    />
                                ),
                            },
                        ],
                    },
                    {
                        title: 'Cloud environments',
                        options: shared.map((environment) => ({
                            value: environment.id,
                            label: environment.name,
                            labelInMenu: (
                                <OptionLabel
                                    title={environment.name}
                                    tag={networkAccessLabel(environment.network_access_level)}
                                    detail={describeDomains(environment)}
                                />
                            ),
                        })),
                        footer: 'Lists environments shared with the project that hold no environment variables.',
                    },
                ]}
            />
            {environmentsFailed ? (
                <span className="text-xs text-danger">
                    Couldn't load cloud environments. Refresh the page to try again.
                </span>
            ) : null}
            {missing ? (
                <LemonBanner type="error">
                    The cloud environment this step used was deleted or is no longer shared with the project. Pick
                    another one, or the step fails when it runs.
                </LemonBanner>
            ) : null}
            {selected?.network_access_level === SandboxEnvironmentNetworkAccessLevelEnumApi.Full ? (
                <LemonBanner type="warning">
                    The agent can send data from this project to any website, including when text from an earlier step
                    tells it to. Pick a narrower environment unless the task needs the open internet.
                </LemonBanner>
            ) : null}
            <div>
                <LemonButton
                    size="xsmall"
                    type="tertiary"
                    icon={<IconPlus />}
                    onClick={() => {
                        startNewEnvironment()
                        updateDraft({ private: false })
                    }}
                >
                    New cloud environment
                </LemonButton>
            </div>
            <CloudEnvironmentModal />
        </div>
    )
}
