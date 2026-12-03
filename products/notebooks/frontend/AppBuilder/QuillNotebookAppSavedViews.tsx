import { IconTrash } from '@posthog/icons'
import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaDescription,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldError,
    FieldLabel,
    Input,
    Item,
    ItemActions,
    ItemContent,
    ItemGroup,
    Skeleton,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { unescapePath } from '~/layout/panel-layout/ProjectTree/utils'

export interface QuillSavedView {
    id: string
    path: string
    href?: string
}

export function QuillNotebookAppSavedViews({
    views,
    name,
    setName,
    error,
    busy,
    loading,
    loaded,
    loadFailed,
    saveDisabledReason,
    onSave,
    onRemove,
    onOpen,
    onRetry,
    onClose,
}: {
    views: QuillSavedView[]
    name: string
    setName: (name: string) => void
    error: string
    busy: boolean
    loading: boolean
    loaded: boolean
    loadFailed: boolean
    saveDisabledReason: string | undefined
    onSave: () => void
    onRemove: (id: string) => void
    onOpen: () => void
    onRetry: () => void
    onClose: () => void
}): JSX.Element {
    return (
        <Credenza open onOpenChange={(open) => !open && onClose()}>
            <CredenzaContent className="sm:max-w-144">
                <CredenzaHeader>
                    <CredenzaTitle>Saved views</CredenzaTitle>
                    <CredenzaDescription>
                        Save this tab and its applied filters to your starred items.
                    </CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody viewportClassName="flex flex-col gap-4">
                    <form
                        className="flex items-end gap-2"
                        onSubmit={(event) => {
                            event.preventDefault()
                            onSave()
                        }}
                    >
                        <Field className="flex-1">
                            <FieldLabel htmlFor="notebook-app-view-name">View name</FieldLabel>
                            <Input
                                id="notebook-app-view-name"
                                value={name}
                                onChange={(event) => setName(event.target.value)}
                                maxLength={120}
                            />
                            {error && <FieldError role="alert">{error}</FieldError>}
                        </Field>
                        <Button
                            type="submit"
                            variant="primary"
                            disabledReason={saveDisabledReason}
                            loading={busy || loading}
                        >
                            Save view
                        </Button>
                    </form>
                    {loadFailed && (
                        <div role="alert" className="flex items-center gap-2">
                            <Text size="xs" variant="destructive">
                                Could not load saved views.
                            </Text>
                            <Button variant="outline" onClick={onRetry}>
                                Try again
                            </Button>
                        </div>
                    )}
                    {views.length > 0 ? (
                        <ItemGroup>
                            {views.map((view) => (
                                <Item key={view.id} size="sm">
                                    <ItemContent className="min-w-0">
                                        <Button
                                            variant="link-foreground"
                                            size="sm"
                                            nativeButton={false}
                                            render={<LinkPrimitive to={view.href} target="_blank" />}
                                            onClick={onOpen}
                                        >
                                            <span className="truncate">{unescapePath(view.path)}</span>
                                        </Button>
                                    </ItemContent>
                                    <ItemActions>
                                        <Button
                                            size="icon-sm"
                                            variant="destructive-outline"
                                            aria-label={`Remove ${unescapePath(view.path)}`}
                                            tooltip={`Remove ${unescapePath(view.path)}`}
                                            disabledReason={
                                                busy || loading ? 'Wait for the saved views to update.' : undefined
                                            }
                                            onClick={() => onRemove(view.id)}
                                        >
                                            <IconTrash />
                                        </Button>
                                    </ItemActions>
                                </Item>
                            ))}
                        </ItemGroup>
                    ) : loadFailed ? null : loaded && !loading ? (
                        <Text size="xs" variant="muted" role="status" render={<p className="m-0" />}>
                            No saved views for this app yet.
                        </Text>
                    ) : (
                        <div role="status" aria-label="Loading saved views…" className="flex flex-col gap-2">
                            <Skeleton className="h-6 w-full" />
                            <Skeleton className="h-6 w-2/3" />
                        </div>
                    )}
                </CredenzaBody>
            </CredenzaContent>
        </Credenza>
    )
}
