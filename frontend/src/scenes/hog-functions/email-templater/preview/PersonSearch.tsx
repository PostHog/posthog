import { useActions } from 'kea'
import { useContext, useState } from 'react'

import { LemonInput } from '@posthog/lemon-ui'

import { PreviewPerson, emailPreviewPersonLogic } from './emailPreviewPersonLogic'
import { EmailPreviewScopeContext } from './EmailPreviewScopeContext'
import { PersonSearchResults } from './PersonSearchResults'

export function PersonSearch({ onPick }: { onPick: (person: PreviewPerson) => void }): JSX.Element {
    const scope = useContext(EmailPreviewScopeContext)
    const { setSearch } = useActions(emailPreviewPersonLogic({ scope }))
    const [search, setSearchValue] = useState('')

    return (
        <div className="flex flex-col gap-1">
            <LemonInput
                type="search"
                size="small"
                placeholder="Search for a person"
                autoFocus
                value={search}
                onChange={(value) => {
                    setSearchValue(value)
                    setSearch(value)
                }}
            />
            <PersonSearchResults search={search} onPick={onPick} />
        </div>
    )
}
