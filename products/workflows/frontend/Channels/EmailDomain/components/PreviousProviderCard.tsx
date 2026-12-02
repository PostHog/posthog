import { useActions, useValues } from 'kea'

import { IconCheck, IconDownload } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { PREVIOUS_PROVIDERS, PreviousProviderLogicProps, previousProviderLogic } from '../previousProviderLogic'

export function PreviousProviderCard(props: PreviousProviderLogicProps): JSX.Element {
    const logic = previousProviderLogic(props)
    const { pickedProvider, importer } = useValues(logic)
    const { pickProvider, openProviderImport } = useActions(logic)
    return (
        <section className="rounded-lg border bg-surface-primary p-5 flex flex-col gap-4">
            <div className="flex flex-col gap-0.5">
                <h2 className="m-0 text-lg font-semibold">Moving from another provider?</h2>
                <p className="m-0 text-sm text-secondary">
                    Optional. Pick the one you sent from before. For some providers, you can bring your suppressions and
                    contacts over.
                </p>
            </div>
            <div className="flex flex-wrap gap-2">
                {PREVIOUS_PROVIDERS.map((provider) => (
                    <LemonButton
                        key={provider}
                        type="secondary"
                        size="small"
                        active={provider === pickedProvider}
                        icon={provider === pickedProvider ? <IconCheck /> : undefined}
                        onClick={() => pickProvider(provider)}
                        data-attr="email-domain-previous-provider"
                    >
                        {provider}
                    </LemonButton>
                ))}
            </div>
            {importer && (
                <LemonButton
                    type="secondary"
                    className="self-start"
                    icon={<IconDownload />}
                    onClick={openProviderImport}
                    data-attr="email-domain-previous-provider-import"
                >
                    Bring your suppressions and contacts from {pickedProvider}
                </LemonButton>
            )}
        </section>
    )
}
