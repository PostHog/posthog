import { useValues } from 'kea'
import { useContext } from 'react'

import { LemonButton, Spinner } from '@posthog/lemon-ui'

import { emailPreviewPersonLogic, PreviewPerson } from './emailPreviewPersonLogic'
import { EmailPreviewScopeContext } from './EmailPreviewScopeContext'

export function PersonSearchResults({
    search,
    onPick,
}: {
    search: string
    onPick: (person: PreviewPerson) => void
}): JSX.Element {
    const scope = useContext(EmailPreviewScopeContext)
    const { searchResults, searchResultsLoading, searchFailed } = useValues(emailPreviewPersonLogic({ scope }))

    return searchResultsLoading ? (
        <Spinner />
    ) : search.trim() && searchFailed ? (
        <span className="text-muted text-xs px-1">Couldn't search people. Try searching again.</span>
    ) : search.trim() && searchResults.length === 0 ? (
        <span className="text-muted text-xs px-1">No one matches this search.</span>
    ) : (
        <>
            {searchResults.map((person) => (
                <LemonButton key={person.id} size="small" fullWidth onClick={() => onPick(person)}>
                    {person.displayName}
                </LemonButton>
            ))}
        </>
    )
}
