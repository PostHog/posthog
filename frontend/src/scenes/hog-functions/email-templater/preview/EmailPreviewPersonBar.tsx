import { useActions, useValues } from 'kea'
import { useContext, useState } from 'react'

import { IconShuffle } from '@posthog/icons'
import { LemonButton, LemonDivider, LemonDropdown } from '@posthog/lemon-ui'

import { CustomPersonForm } from './CustomPersonForm'
import { emailPreviewPersonLogic } from './emailPreviewPersonLogic'
import { EmailPreviewScopeContext } from './EmailPreviewScopeContext'
import { PersonSearch } from './PersonSearch'

/** Says whose values fill the preview, and lets the viewer swap who that is. */
export function EmailPreviewPersonBar({
    templates,
    unresolvedCount,
    actions,
}: {
    templates: string[]
    unresolvedCount: number
    /** Sits at the far end of the bar, such as a way into the editor. */
    actions?: React.ReactNode
}): JSX.Element {
    const scope = useContext(EmailPreviewScopeContext)
    const { previewPerson, personsLoading, personsFailed } = useValues(emailPreviewPersonLogic({ scope }))
    const { shufflePerson, pickPerson } = useActions(emailPreviewPersonLogic({ scope }))
    const [open, setOpen] = useState(false)

    return (
        <div className="ph-no-capture relative z-10 flex flex-col gap-0.5 px-2 py-1 border-b bg-surface-secondary text-xs">
            <div className="flex items-center gap-2 min-w-0">
                <span className="text-muted shrink-0">Previewing as</span>
                <LemonDropdown
                    visible={open}
                    onClickOutside={() => setOpen(false)}
                    closeOnClickInside={false}
                    overlay={
                        <div className="ph-no-capture flex flex-col gap-2 p-1 w-64">
                            {(personsFailed || !previewPerson) && (
                                <span className="text-muted text-xs">
                                    {personsFailed
                                        ? "Couldn't load a person to preview. Search for a person or fill in a custom person."
                                        : 'Search for a person or fill in a custom person.'}
                                </span>
                            )}
                            <PersonSearch
                                onPick={(person) => {
                                    pickPerson(person)
                                    setOpen(false)
                                }}
                            />
                            <LemonDivider className="my-0" />
                            <span className="font-semibold">Custom person</span>
                            <CustomPersonForm templates={templates} onDone={() => setOpen(false)} />
                        </div>
                    }
                >
                    <LemonButton
                        size="xsmall"
                        type="secondary"
                        loading={personsLoading}
                        onClick={() => setOpen(!open)}
                        className="min-w-0"
                        data-attr="email-preview-person-picker"
                    >
                        <span className="truncate">
                            {previewPerson?.displayName ?? (personsFailed ? 'Choose a person' : 'No one yet')}
                        </span>
                    </LemonButton>
                </LemonDropdown>
                {!personsFailed && (
                    <LemonButton
                        size="xsmall"
                        icon={<IconShuffle />}
                        tooltip="Random person"
                        onClick={shufflePerson}
                        data-attr="email-preview-random-person"
                    />
                )}
                {actions && <div className="ml-auto shrink-0">{actions}</div>}
            </div>
            {unresolvedCount > 0 && (
                <span className="text-warning">
                    {unresolvedCount === 1 ? '1 field' : `${unresolvedCount} fields`} empty for this person
                </span>
            )}
        </div>
    )
}
