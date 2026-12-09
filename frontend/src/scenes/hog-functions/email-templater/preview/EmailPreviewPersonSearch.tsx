import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { useContext, useState } from 'react'

import { LemonButton, LemonInput } from '@posthog/lemon-ui'

import { emailPreviewPersonLogic, PreviewPerson } from './emailPreviewPersonLogic'
import { EmailPreviewScopeContext } from './EmailPreviewScopeContext'
import { PersonSearchResults } from './PersonSearchResults'

export function EmailPreviewPersonSearch({ onPick }: { onPick: (person: PreviewPerson) => void }): JSX.Element {
    const scope = useContext(EmailPreviewScopeContext)
    const { setSearch } = useActions(emailPreviewPersonLogic({ scope }))
    const { searchResultsLoading } = useValues(emailPreviewPersonLogic({ scope }))
    const [search, setSearchValue] = useState('')
    const [submittedSearch, setSubmittedSearch] = useState('')
    const term = search.trim()
    const sameSearchPending = searchResultsLoading && term === submittedSearch

    function submitSearch(): void {
        if (term && !sameSearchPending) {
            setSubmittedSearch(term)
            posthog.capture('email preview person search submitted')
            setSearch(term)
        }
    }

    return (
        <div className="flex flex-col gap-1">
            <LemonInput
                type="search"
                size="small"
                placeholder="Search for a person"
                autoFocus
                value={search}
                onChange={setSearchValue}
                onPressEnter={(event) => {
                    event.preventDefault()
                    submitSearch()
                }}
            />
            <LemonButton
                size="small"
                type="secondary"
                onClick={submitSearch}
                loading={sameSearchPending}
                disabledReason={!term ? 'Enter a search term' : undefined}
                data-attr="email-preview-person-search"
            >
                Search
            </LemonButton>
            {submittedSearch && (submittedSearch === term || searchResultsLoading) && (
                <PersonSearchResults search={submittedSearch} onPick={onPick} />
            )}
        </div>
    )
}
