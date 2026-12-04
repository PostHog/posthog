import {
    Combobox,
    ComboboxContent,
    ComboboxEmpty,
    ComboboxInput,
    ComboboxItem,
    ComboboxList,
    Spinner,
} from '@posthog/quill'

import { useRepositories } from 'lib/integrations/GitHubIntegrationHelpers'

export function New01RepositorySelect({
    integrationId,
    value,
    onChange,
}: {
    integrationId: number
    value: string
    onChange: (value: string) => void
}): JSX.Element {
    const { options, loading } = useRepositories(integrationId, { valueKey: 'full_name' })
    return loading ? (
        <Spinner />
    ) : (
        <Combobox
            items={options.map(({ key }) => key)}
            value={value || null}
            onValueChange={(repository) => onChange(repository ?? '')}
        >
            <ComboboxInput
                aria-label="GitHub repository"
                placeholder="Choose a GitHub repository"
                data-attr="select-github-repository"
            />
            <ComboboxContent>
                <ComboboxEmpty>No matching repositories</ComboboxEmpty>
                <ComboboxList>
                    {(repository: string) => (
                        <ComboboxItem key={repository} value={repository}>
                            {repository}
                        </ComboboxItem>
                    )}
                </ComboboxList>
            </ComboboxContent>
        </Combobox>
    )
}
