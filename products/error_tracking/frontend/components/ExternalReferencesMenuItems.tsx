import { IconExternal, IconPlus } from '@posthog/icons'

import { ICONS } from 'lib/integrations/utils'
import { IconBlank, IconLink } from 'lib/lemon-ui/icons'
import { newInternalTab } from 'lib/utils/newInternalTab'
import { urls } from 'scenes/urls'

import { SceneMenuBarItem, SceneMenuBarSubMenu } from '~/layout/scenes/components/SceneMenuBar'
import { IntegrationKind, IntegrationType } from '~/types'

import { useExternalReferenceActions } from './ExternalReferences'

function IntegrationLogo({ kind }: { kind: IntegrationKind }): JSX.Element {
    return <img src={ICONS[kind]} alt="" className="size-3.5 rounded-xs" />
}

function IntegrationActionItems({
    integrations,
    icon,
    label,
    busy,
    onSelect,
    dataAttr,
}: {
    integrations: IntegrationType[]
    icon: JSX.Element
    label: string
    busy: boolean
    onSelect: (integration: IntegrationType) => void
    dataAttr: string
}): JSX.Element {
    if (integrations.length === 1) {
        return (
            <SceneMenuBarItem
                opensFloatingUi
                disabled={busy}
                description={integrations[0].display_name}
                onClick={() => onSelect(integrations[0])}
                data-attr={dataAttr}
            >
                {icon}
                {label}
            </SceneMenuBarItem>
        )
    }
    return (
        <SceneMenuBarSubMenu
            withIconBlank={false}
            label={
                <>
                    {icon}
                    {label}
                </>
            }
        >
            {integrations.map((integration) => (
                <SceneMenuBarItem
                    key={integration.id}
                    opensFloatingUi
                    disabled={busy}
                    onClick={() => onSelect(integration)}
                    data-attr={dataAttr}
                >
                    <IntegrationLogo kind={integration.kind} />
                    {integration.display_name}
                </SceneMenuBarItem>
            ))}
        </SceneMenuBarSubMenu>
    )
}

/**
 * The issue's linked external issues as Metadata menu items. Each linked issue opens in a new tab, and the
 * create and link items start the same flows as the side panel's buttons.
 */
export function ExternalReferencesMenuItems(): JSX.Element {
    const { loading, busy, references, integrations, labelFor, providerFor, trackClick, createIssue, linkIssue } =
        useExternalReferenceActions()

    if (loading) {
        return (
            <SceneMenuBarItem disabled>
                <IconBlank />
                Loading linked issues
            </SceneMenuBarItem>
        )
    }

    return (
        <>
            {references.map((reference) => (
                <SceneMenuBarItem
                    key={reference.id}
                    description={[providerFor(reference), reference.external_id].filter(Boolean).join(' ')}
                    onClick={() => {
                        trackClick(reference)
                        newInternalTab(reference.external_url)
                    }}
                    data-attr="error-tracking-issue-menubar-external-issue"
                >
                    <IconExternal />
                    {labelFor(reference)}
                </SceneMenuBarItem>
            ))}
            {integrations.length === 0 ? (
                <SceneMenuBarItem
                    onClick={() =>
                        newInternalTab(urls.settings('environment-error-tracking', 'error-tracking-integrations'))
                    }
                    data-attr="error-tracking-issue-menubar-setup-integrations"
                >
                    <IconBlank />
                    Set up integrations
                </SceneMenuBarItem>
            ) : (
                <>
                    <IntegrationActionItems
                        integrations={integrations}
                        icon={<IconPlus />}
                        label="Create issue"
                        busy={busy}
                        onSelect={createIssue}
                        dataAttr="error-tracking-issue-menubar-create-external-issue"
                    />
                    <IntegrationActionItems
                        integrations={integrations}
                        icon={<IconLink />}
                        label="Link existing issue"
                        busy={busy}
                        onSelect={linkIssue}
                        dataAttr="error-tracking-issue-menubar-link-external-issue"
                    />
                </>
            )}
        </>
    )
}
