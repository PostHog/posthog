import { useValues } from 'kea'

import { LemonInputSelect } from '@posthog/lemon-ui'

import { QuillMemberSelectMultiple } from 'lib/components/QuillMemberSelectMultiple'
import { mentionRolesLogic } from 'lib/components/RichContentEditor/mentionRolesLogic'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

const PLACEHOLDER = 'Search for organization roles'
const DATA_ATTR = 'alert-email-recipient-roles'

export function AlertRecipientRoleSelect({
    value,
    onChange,
}: {
    value: string[]
    onChange: (value: string[]) => void
}): JSX.Element {
    const { roles, rolesLoaded, rolesLoading } = useValues(mentionRolesLogic)
    const quill = useQuillSurface()
    const options = roles.map(({ id, name }) => ({ key: id, value: id, label: name }))

    return (
        <div className="flex flex-col gap-1">
            {quill ? (
                <QuillMemberSelectMultiple
                    options={options}
                    value={value}
                    onChange={onChange}
                    loading={rolesLoading}
                    placeholder={PLACEHOLDER}
                    dataAttr={DATA_ATTR}
                />
            ) : (
                <LemonInputSelect
                    mode="multiple"
                    options={options}
                    value={value}
                    onChange={onChange}
                    loading={rolesLoading}
                    placeholder={PLACEHOLDER}
                    data-attr={DATA_ATTR}
                />
            )}
            {!rolesLoaded && !rolesLoading && (
                <p className="m-0 text-xs text-muted">Could not load roles. You can still select project members.</p>
            )}
        </div>
    )
}
