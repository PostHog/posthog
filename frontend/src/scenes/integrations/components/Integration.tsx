import { useValues } from 'kea'
import { PropsWithChildren, useMemo } from 'react'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { IntegrationView } from 'lib/integrations/IntegrationView'
import { cn } from 'lib/utils/css-classes'

import { IntegrationKind, IntegrationType } from '~/types'

export function Integration({
    kind,
    centered,
    children,
    integrationSuffix,
}: PropsWithChildren<{ kind: IntegrationKind; centered?: boolean; integrationSuffix?: JSX.Element }>): JSX.Element {
    const integrations = useIntegrations(kind)

    return (
        // w-full because callers such as the Self-driving welcome screen place this in an items-start column,
        // which sizes it to its content. A LemonBanner child is a size container with no intrinsic width,
        // so without a button next to it the column collapses to a few pixels.
        <div className="flex w-full flex-col">
            <div className="flex flex-col gap-y-2">
                {integrations.map((integration) => (
                    <IntegrationView key={integration.id} integration={integration} suffix={integrationSuffix} />
                ))}
                <div className={cn('flex', centered && 'justify-center')}>{children}</div>
            </div>
        </div>
    )
}

export function useIntegrations(kind: IntegrationKind): IntegrationType[] {
    const { getIntegrationsByKind } = useValues(integrationsLogic)

    return useMemo(() => getIntegrationsByKind([kind] satisfies IntegrationKind[]), [getIntegrationsByKind, kind])
}
