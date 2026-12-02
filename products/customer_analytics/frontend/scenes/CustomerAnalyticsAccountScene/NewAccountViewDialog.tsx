import { useActions, useValues } from 'kea'

import {
    Button,
    Card,
    Dialog,
    DialogBody,
    DialogContent,
    DialogDescription,
    DialogHeader,
    DialogTitle,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Heading,
    Input,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    Skeleton,
    Spinner,
    Text,
} from '@posthog/quill'

import { SCRATCH_TEMPLATE_ID, newAccountViewDialogLogic } from './newAccountViewDialogLogic'

const SKELETON_CARD_COUNT = 4
const TEMPLATE_GRID = 'grid gap-2 @min-[36rem]/new-account-view:grid-cols-2'

interface NewAccountViewDialogProps {
    projectId: number
    accountId: string
}

export function NewAccountViewDialog({ projectId, accountId }: NewAccountViewDialogProps): JSX.Element {
    const logic = newAccountViewDialogLogic({ projectId, accountId })
    const { isOpen, filter, templates, templatesLoading, templatesLoadFailed, templateGroups, creatingTemplateId } =
        useValues(logic)
    const { closeDialog, setFilter, createView, loadTemplates } = useActions(logic)
    const scratchDisabledReason =
        creatingTemplateId && creatingTemplateId !== SCRATCH_TEMPLATE_ID ? 'Creating a view' : undefined

    const renderBody = (): JSX.Element => {
        if (templatesLoadFailed) {
            return (
                <Item tone="destructive" size="sm" className="flex-wrap">
                    <ItemContent>
                        <ItemDescription>
                            Couldn't load the templates. Try again, or start from scratch.
                        </ItemDescription>
                    </ItemContent>
                    <ItemActions>
                        <Button variant="outline" onClick={loadTemplates} loading={templatesLoading}>
                            Try again
                        </Button>
                    </ItemActions>
                </Item>
            )
        }
        if (templatesLoading || templates === null) {
            return (
                <div role="status" aria-label="Loading templates" className={TEMPLATE_GRID}>
                    {Array.from({ length: SKELETON_CARD_COUNT }, (_, index) => (
                        <Skeleton key={index} className="h-16" />
                    ))}
                </div>
            )
        }
        if (templateGroups.length === 0) {
            return (
                <Empty>
                    <EmptyHeader>
                        <EmptyTitle>{filter.trim() ? 'No templates match your filter' : 'No templates yet'}</EmptyTitle>
                        <EmptyDescription>Start from scratch to build a view from a blank dashboard.</EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button
                            variant="outline"
                            onClick={() => createView(null)}
                            loading={creatingTemplateId === SCRATCH_TEMPLATE_ID}
                            disabledReason={scratchDisabledReason}
                            data-attr="account-view-new-from-scratch-empty"
                        >
                            Start from scratch
                        </Button>
                    </EmptyContent>
                </Empty>
            )
        }
        return (
            <div className="flex flex-col gap-4">
                {templateGroups.map((group) => (
                    <section key={group.label} className="flex flex-col gap-2">
                        <Heading size="sm" render={<h3 className="m-0" />}>
                            {group.label}
                        </Heading>
                        <div className={TEMPLATE_GRID}>
                            {group.templates.map((template) => (
                                <Card key={template.id} size="sm" className="p-0">
                                    <button
                                        type="button"
                                        className="flex w-full items-start gap-2 px-3 py-2 text-left hover:bg-fill-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
                                        onClick={() => createView(template)}
                                        disabled={!!creatingTemplateId}
                                        data-attr="account-view-new-from-template"
                                    >
                                        <span className="flex min-w-0 flex-1 flex-col gap-1">
                                            <Text size="xs" weight="medium" render={<span className="truncate" />}>
                                                {template.name}
                                            </Text>
                                            {template.description ? (
                                                <Text
                                                    size="xs"
                                                    variant="muted"
                                                    render={<span className="line-clamp-2" />}
                                                >
                                                    {template.description}
                                                </Text>
                                            ) : null}
                                        </span>
                                        {creatingTemplateId === template.id ? <Spinner /> : null}
                                    </button>
                                </Card>
                            ))}
                        </div>
                    </section>
                ))}
            </div>
        )
    }

    return (
        <Dialog
            open={isOpen}
            onOpenChange={(open: boolean) => {
                if (!open && !creatingTemplateId) {
                    closeDialog()
                }
            }}
        >
            <DialogContent size="wide" className="@container/new-account-view">
                <DialogHeader>
                    <DialogTitle>New account view</DialogTitle>
                    <DialogDescription>
                        Start from a template your team set up, or from a blank dashboard.
                    </DialogDescription>
                    <div className="flex flex-wrap items-center gap-2">
                        <Input
                            size="sm"
                            type="search"
                            placeholder="Filter templates"
                            aria-label="Filter templates"
                            value={filter}
                            onChange={(event: React.ChangeEvent<HTMLInputElement>) => setFilter(event.target.value)}
                            className="min-w-48 flex-1"
                            data-attr="account-view-new-filter"
                        />
                        <Button
                            variant="primary"
                            onClick={() => createView(null)}
                            loading={creatingTemplateId === SCRATCH_TEMPLATE_ID}
                            disabledReason={scratchDisabledReason}
                            data-attr="account-view-new-from-scratch"
                        >
                            Start from scratch
                        </Button>
                    </div>
                </DialogHeader>
                <DialogBody>{renderBody()}</DialogBody>
            </DialogContent>
        </Dialog>
    )
}
