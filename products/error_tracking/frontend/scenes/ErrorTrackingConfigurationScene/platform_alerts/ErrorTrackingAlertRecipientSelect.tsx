import { useActions, useValues } from 'kea'

import { LemonInputSelect } from '@posthog/lemon-ui'

import { QuillMemberSelectMultiple } from 'lib/components/QuillMemberSelectMultiple'
import { mentionRolesLogic } from 'lib/components/RichContentEditor/mentionRolesLogic'
import { useOnMountEffect } from 'lib/hooks/useOnMountEffect'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { fullNameOrEmail } from 'lib/utils/strings'

import { membersLogic } from '~/models/membersLogic'

import { ErrorTrackingAlertRecipientSelection } from './errorTrackingAlertDestinations'

export function ErrorTrackingAlertRecipientSelect({
    value,
    onChange,
}: {
    value: ErrorTrackingAlertRecipientSelection
    onChange: (selection: ErrorTrackingAlertRecipientSelection) => void
}): JSX.Element {
    const { meFirstMembers, membersLoading } = useValues(membersLogic)
    const { ensureAllMembersLoaded } = useActions(membersLogic)
    const { roles, rolesLoaded, rolesLoading } = useValues(mentionRolesLogic)
    const quill = useQuillSurface()
    useOnMountEffect(ensureAllMembersLoaded)

    const options = [
        ...roles.map(({ id, name }) => ({ key: `role:${id}`, value: `role:${id}`, label: `${name} (role)` })),
        ...meFirstMembers.map(({ user }) => ({
            key: `user:${user.id}`,
            value: `user:${user.id}`,
            label: fullNameOrEmail(user),
        })),
    ]
    const selected = [...value.userIds.map((id) => `user:${id}`), ...value.roleIds.map((id) => `role:${id}`)]
    const updateSelection = (keys: string[]): void => {
        onChange({
            userIds: keys.filter((key) => key.startsWith('user:')).map((key) => Number(key.slice(5))),
            roleIds: keys.filter((key) => key.startsWith('role:')).map((key) => key.slice(5)),
        })
    }
    const loading = membersLoading || rolesLoading
    const placeholder = 'Search for members or roles'

    return (
        <div className="flex min-w-0 flex-col gap-1">
            {quill ? (
                <QuillMemberSelectMultiple
                    options={options}
                    value={selected}
                    onChange={updateSelection}
                    loading={loading}
                    placeholder={placeholder}
                />
            ) : (
                <LemonInputSelect
                    mode="multiple"
                    options={options}
                    value={selected}
                    onChange={updateSelection}
                    loading={loading}
                    placeholder={placeholder}
                    allowCustomValues={false}
                    data-attr="subscribed-users"
                />
            )}
            {!rolesLoaded && !rolesLoading && (
                <p className="m-0 text-xs text-muted">Could not load roles. You can still select project members.</p>
            )}
        </div>
    )
}
