import type { ReactNode } from 'react'

import { IconPlus, IconSearch } from '@posthog/icons'
import {
    Card,
    CardGroup,
    Empty,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    InputGroupText,
    Skeleton,
    Text,
} from '@posthog/quill'

import { MarkdownNotebookEntityListPickerItem } from './markdownNotebookEntityListPickerItems'
import { QuillNotebookPickerDialog } from './QuillNotebookPickerDialog'

type QuillMarkdownNotebookEntityListPickerProps = {
    isOpen: boolean
    title: string
    searchPlaceholder: string
    entityIcon?: ReactNode
    search: string
    setSearch: (search: string) => void
    items: MarkdownNotebookEntityListPickerItem[]
    isLoading: boolean
    onClose: () => void
    onSelect: (item: MarkdownNotebookEntityListPickerItem) => void
}

function QuillEntityListPickerRows({
    items,
    entityIcon,
    onSelect,
}: Pick<QuillMarkdownNotebookEntityListPickerProps, 'items' | 'entityIcon' | 'onSelect'>): JSX.Element {
    return (
        <CardGroup size="sm">
            {items.map((item) => (
                <Card key={item.id} size="sm" className="p-0">
                    <button
                        type="button"
                        className="group flex w-full min-w-0 items-center gap-3 px-3 py-2 text-start hover:bg-fill-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        title="Click to select"
                        onClick={() => onSelect(item)}
                    >
                        {entityIcon ? (
                            <span className="shrink-0 text-xl text-muted-foreground">{entityIcon}</span>
                        ) : null}
                        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                            <Text size="xs" weight="medium" render={<span className="truncate" />}>
                                {item.name}
                            </Text>
                            {item.description ? (
                                <Text size="xs" variant="muted" render={<span className="line-clamp-2" />}>
                                    {item.description}
                                </Text>
                            ) : null}
                        </span>
                        <IconPlus className="shrink-0 text-muted-foreground opacity-0 group-hover:opacity-100 group-focus-visible:opacity-100" />
                    </button>
                </Card>
            ))}
        </CardGroup>
    )
}

export function QuillMarkdownNotebookEntityListPicker({
    isOpen,
    title,
    searchPlaceholder,
    entityIcon,
    search,
    setSearch,
    items,
    isLoading,
    onClose,
    onSelect,
}: QuillMarkdownNotebookEntityListPickerProps): JSX.Element {
    return (
        <QuillNotebookPickerDialog
            isOpen={isOpen}
            title={title}
            onClose={onClose}
            closeDataAttr="markdown-notebook-entity-picker-cancel"
        >
            <InputGroup>
                <InputGroupAddon align="inline-start">
                    <InputGroupText>
                        <IconSearch />
                    </InputGroupText>
                </InputGroupAddon>
                <InputGroupInput
                    type="search"
                    aria-label={searchPlaceholder}
                    placeholder={searchPlaceholder}
                    autoFocus
                    value={search}
                    onChange={(event) => setSearch(event.target.value)}
                />
            </InputGroup>
            {isLoading ? (
                <div className="flex flex-col gap-1" aria-busy="true">
                    {Array.from({ length: 5 }, (_, index) => (
                        <Skeleton key={index} className="h-10 w-full" />
                    ))}
                </div>
            ) : items.length ? (
                <QuillEntityListPickerRows items={items} entityIcon={entityIcon} onSelect={onSelect} />
            ) : (
                <Empty>
                    <EmptyHeader>
                        <EmptyTitle>Nothing found</EmptyTitle>
                        {search ? <EmptyDescription>Try a different search.</EmptyDescription> : null}
                    </EmptyHeader>
                </Empty>
            )}
        </QuillNotebookPickerDialog>
    )
}
