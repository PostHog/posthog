import { useActions, useValues } from 'kea'
import { Dispatch, SetStateAction, useState } from 'react'

import { IconTrash } from '@posthog/icons'
import { LemonButton, LemonInput, LemonModal } from '@posthog/lemon-ui'
import { Button, Text } from '@posthog/quill'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { OrganizationMembershipLevel } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { Link } from 'lib/lemon-ui/Link'
import { organizationLogic } from 'scenes/organizationLogic'
import { projectLogic } from 'scenes/projectLogic'
import { urls } from 'scenes/urls'

import { QuillDeleteProjectDialog } from './QuillDeleteProjectDialog'

export function DeleteProjectModal({
    isOpen,
    setIsOpen,
}: {
    isOpen: boolean
    setIsOpen: Dispatch<SetStateAction<boolean>>
}): JSX.Element {
    const { currentProject, projectBeingDeleted } = useValues(projectLogic)
    const { currentOrganization } = useValues(organizationLogic)
    const { deleteProject } = useActions(projectLogic)

    const [isDeletionConfirmed, setIsDeletionConfirmed] = useState(false)
    const [roleError, setRoleError] = useState<string | null>(null)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const isDeletionInProgress = !!currentProject && projectBeingDeleted?.id === currentProject.id

    const allTeamsOfProject =
        currentProject && currentOrganization
            ? currentOrganization.teams.filter((team) => team.project_id === currentProject.id)
            : []

    const dismiss = (): void => {
        setRoleError(null)
        setIsOpen(false)
    }
    const closeModal = isDeletionInProgress ? undefined : dismiss
    const deleteCurrentProject = currentProject ? () => deleteProject(currentProject, setRoleError) : undefined
    const roleNotice = roleError && (
        <div role="alert" className="rounded border border-danger p-3 text-sm">
            <p className="m-0 mb-2">{roleError}</p>
            <Link to={urls.settings('organization-roles')} onClick={dismiss}>
                View organization roles
            </Link>
        </div>
    )
    const handleConfirmationChange = (value: string): void => {
        if (currentProject) {
            setIsDeletionConfirmed(value.toLowerCase() === currentProject.name.toLowerCase())
        }
    }

    if (todayRailNav) {
        return (
            <QuillDeleteProjectDialog
                isOpen={isOpen}
                onClose={closeModal}
                onCancel={dismiss}
                roleNotice={roleNotice}
                projectName={currentProject?.name}
                environmentNames={allTeamsOfProject.map((team) => ({ id: team.id, name: team.name }))}
                isDeletionConfirmed={isDeletionConfirmed}
                isDeletionInProgress={isDeletionInProgress}
                onConfirmationChange={handleConfirmationChange}
                onDelete={deleteCurrentProject}
            />
        )
    }

    return (
        <LemonModal
            title="Delete the project and its data?"
            onClose={closeModal}
            footer={
                <>
                    <LemonButton
                        disabledReason={isDeletionInProgress && 'Deleting...'}
                        type="secondary"
                        onClick={dismiss}
                    >
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="secondary"
                        disabled={!isDeletionConfirmed}
                        loading={isDeletionInProgress}
                        data-attr="delete-project-ok"
                        status="danger"
                        onClick={deleteCurrentProject}
                    >{`Delete ${currentProject ? currentProject.name : 'the current project'}`}</LemonButton>
                </>
            }
            isOpen={isOpen}
        >
            <p>
                Project deletion <b>cannot be undone</b>. You will lose all environments and their data (
                <b>including events</b>):
                <ul className="list-disc list-inside ml-4 mt-1">
                    {allTeamsOfProject.map((team) => (
                        <li key={team.id}>{team.name}</li>
                    ))}
                </ul>
            </p>
            <p className="mt-2 p-2 bg-bg-3000 rounded text-sm">
                <strong>Note:</strong> For projects with lots of data, cleanup may take several hours. We'll send you an
                email when the process is complete.
            </p>
            <p>
                Please type <strong>{currentProject ? currentProject.name : "this project's name"}</strong> to confirm.
            </p>
            <LemonInput type="text" onChange={handleConfirmationChange} />
            {roleNotice}
        </LemonModal>
    )
}

export function ProjectDangerZone(): JSX.Element {
    const { currentProject } = useValues(projectLogic)
    const [isModalVisible, setIsModalVisible] = useState(false)

    const restrictedReason = useRestrictedArea({
        minimumAccessLevel: OrganizationMembershipLevel.Admin,
        scope: RestrictionScope.Project,
    })
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    const openModal = (): void => setIsModalVisible(true)

    if (todayRailNav) {
        return (
            <div className="flex flex-col items-start gap-2">
                {!restrictedReason && (
                    <Text size="xs" variant="destructive" render={<p className="m-0" />}>
                        This is <b>irreversible</b>. Please be certain.
                    </Text>
                )}
                <Button
                    variant="destructive-outline"
                    onClick={openModal}
                    data-attr="delete-project-button"
                    disabledReason={restrictedReason}
                >
                    <IconTrash />
                    Delete {currentProject?.name || 'the current project'}
                </Button>
                <DeleteProjectModal isOpen={isModalVisible} setIsOpen={setIsModalVisible} />
            </div>
        )
    }

    return (
        <>
            <div className="text-danger">
                <div className="mt-4">
                    {!restrictedReason && (
                        <p className="text-danger">
                            This is <b>irreversible</b>. Please be certain.
                        </p>
                    )}
                    <LemonButton
                        status="danger"
                        type="secondary"
                        onClick={openModal}
                        data-attr="delete-project-button"
                        icon={<IconTrash />}
                        disabledReason={restrictedReason}
                    >
                        Delete {currentProject?.name || 'the current project'}
                    </LemonButton>
                </div>
            </div>
            <DeleteProjectModal isOpen={isModalVisible} setIsOpen={setIsModalVisible} />
        </>
    )
}
