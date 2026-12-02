import { useActions, useValues } from 'kea'

import { IconPencil, IconPlus, IconTrash } from '@posthog/icons'
import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Empty,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Heading,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    ItemGroup,
    ItemTitle,
    Skeleton,
    Text,
} from '@posthog/quill'

import { RestrictionScope, useRestrictedArea } from 'lib/components/RestrictedArea'
import { TeamMembershipLevel } from 'lib/constants'

import { AccountViewTemplateDialog } from './AccountViewTemplateDialog'
import { accountViewTemplatesConfigLogic } from './accountViewTemplatesConfigLogic'

const SKELETON_ROW_COUNT = 3

export function AccountViewTemplatesConfig({ projectId }: { projectId: number }): JSX.Element {
    const logic = accountViewTemplatesConfigLogic({ projectId })
    const { templates, templatesLoading, templatesLoadFailed, deletingTemplate, deleting } = useValues(logic)
    const { loadTemplates, openCreateDialog, openEditDialog, setDeletingTemplate, deleteTemplate } = useActions(logic)
    const restrictedReason = useRestrictedArea({
        scope: RestrictionScope.Project,
        minimumAccessLevel: TeamMembershipLevel.Admin,
    })

    const renderTemplates = (): JSX.Element => {
        if (templatesLoadFailed) {
            return (
                <Item tone="destructive" size="sm" className="flex-wrap">
                    <ItemContent>
                        <ItemDescription>Couldn't load the account view templates.</ItemDescription>
                    </ItemContent>
                    <ItemActions>
                        <Button variant="outline" onClick={loadTemplates} loading={templatesLoading}>
                            Try again
                        </Button>
                    </ItemActions>
                </Item>
            )
        }
        if (templates === null) {
            return (
                <div role="status" aria-label="Loading templates" className="flex flex-col gap-2">
                    {Array.from({ length: SKELETON_ROW_COUNT }, (_, index) => (
                        <Skeleton key={index} className="h-10" />
                    ))}
                </div>
            )
        }
        if (templates.length === 0) {
            return (
                <Empty>
                    <EmptyHeader>
                        <EmptyTitle>No templates yet</EmptyTitle>
                        <EmptyDescription>
                            {restrictedReason
                                ? 'A project admin can add templates for your team.'
                                : 'Create a template so people can start a new account view from it.'}
                        </EmptyDescription>
                    </EmptyHeader>
                </Empty>
            )
        }
        return (
            <ItemGroup>
                {templates.map((template) => (
                    <Item key={template.id} variant="outline" size="sm">
                        <ItemContent>
                            <ItemTitle>{template.name}</ItemTitle>
                            <ItemDescription>
                                {template.role ? template.role.name || 'Deleted role' : 'Everyone'}
                                {template.description ? `. ${template.description}` : ''}
                            </ItemDescription>
                        </ItemContent>
                        <ItemActions>
                            <Button
                                size="icon-sm"
                                aria-label="Edit template"
                                tooltip="Edit template"
                                disabledReason={restrictedReason ?? undefined}
                                onClick={() => openEditDialog(template)}
                                data-attr="account-view-template-edit"
                            >
                                <IconPencil />
                            </Button>
                            <Button
                                size="icon-sm"
                                aria-label="Delete template"
                                tooltip="Delete template"
                                disabledReason={restrictedReason ?? undefined}
                                onClick={() => setDeletingTemplate(template)}
                                data-attr="account-view-template-delete"
                            >
                                <IconTrash />
                            </Button>
                        </ItemActions>
                    </Item>
                ))}
            </ItemGroup>
        )
    }

    return (
        <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-col gap-1">
                    <Heading size="sm" render={<h3 className="m-0" />}>
                        Account view templates
                    </Heading>
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        People start new dashboards v2 account views from these templates. A template for a role shows
                        only to that role's members.
                    </Text>
                </div>
                <Button
                    variant="outline"
                    onClick={openCreateDialog}
                    disabledReason={restrictedReason ?? undefined}
                    data-attr="account-view-template-new"
                >
                    <IconPlus />
                    New template
                </Button>
            </div>
            {renderTemplates()}
            <AccountViewTemplateDialog projectId={projectId} />
            <AlertDialog
                open={!!deletingTemplate}
                onOpenChange={(open: boolean) => {
                    if (!open && !deleting) {
                        setDeletingTemplate(null)
                    }
                }}
            >
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>Delete template?</AlertDialogTitle>
                        <AlertDialogDescription>
                            People can no longer start a view from "{deletingTemplate?.name}". Views already created
                            from it stay as they are.
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogClose render={<Button variant="outline" />} disabled={deleting}>
                            Cancel
                        </AlertDialogClose>
                        <Button
                            variant="destructive-outline"
                            onClick={deleteTemplate}
                            loading={deleting}
                            data-attr="account-view-template-delete-confirm"
                        >
                            Delete
                        </Button>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </div>
    )
}
