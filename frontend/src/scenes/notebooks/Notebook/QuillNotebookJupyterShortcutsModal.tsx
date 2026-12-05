import {
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaDescription,
    CredenzaHeader,
    CredenzaTitle,
    Heading,
    Kbd,
    KbdGroup,
    Table,
    TableBody,
    TableCell,
    TableRow,
    Text,
} from '@posthog/quill'

import { isMac } from 'lib/utils/dom'

import { HotKeyOrModifier } from '~/types'

import {
    COMMAND_MODE_SHORTCUTS,
    EDIT_MODE_SHORTCUTS,
    NotebookJupyterShortcut,
    SHORTCUTS_MODAL_DESCRIPTION,
    SHORTCUTS_MODAL_TITLE,
} from './notebookJupyterShortcuts'

const IS_MAC = isMac()
const KEY_LABELS: Partial<Record<HotKeyOrModifier, string>> = {
    shift: '⇧',
    command: IS_MAC ? '⌘' : 'Ctrl',
    option: IS_MAC ? '⌥' : 'Alt',
    arrowup: '↑',
    arrowdown: '↓',
    enter: 'Enter',
    escape: 'Esc',
    tab: 'Tab',
    forwardslash: '/',
    minus: '−',
}

const keyLabel = (key: HotKeyOrModifier): string => KEY_LABELS[key] ?? key.toUpperCase()

function ShortcutKeys({ shortcut }: { shortcut: NotebookJupyterShortcut }): JSX.Element {
    return (
        <span className="flex flex-wrap items-center gap-1">
            {shortcut.keys.map((keys, index) => (
                <span key={index} className="flex items-center gap-1">
                    {index > 0 ? (
                        <Text size="xs" variant="muted" render={<span />}>
                            {shortcut.sequence ? ',' : 'or'}
                        </Text>
                    ) : null}
                    <KbdGroup>
                        {keys.map((key) => (
                            <Kbd key={key}>{keyLabel(key)}</Kbd>
                        ))}
                    </KbdGroup>
                </span>
            ))}
        </span>
    )
}

function QuillShortcutTable({
    title,
    shortcuts,
}: {
    title: string
    shortcuts: NotebookJupyterShortcut[]
}): JSX.Element {
    return (
        <section className="flex min-w-60 flex-1 flex-col gap-2">
            <Heading size="sm" render={<h4 className="m-0" />}>
                {title}
            </Heading>
            <Table>
                <TableBody>
                    {shortcuts.map((shortcut) => (
                        <TableRow key={shortcut.description}>
                            <TableCell className="whitespace-nowrap">
                                <ShortcutKeys shortcut={shortcut} />
                            </TableCell>
                            <TableCell>
                                <Text size="xs" variant="muted" render={<span />}>
                                    {shortcut.description}
                                </Text>
                            </TableCell>
                        </TableRow>
                    ))}
                </TableBody>
            </Table>
        </section>
    )
}

export function QuillNotebookJupyterShortcutsModal({
    isOpen,
    onClose,
}: {
    isOpen: boolean
    onClose: () => void
}): JSX.Element {
    return (
        <Credenza
            open={isOpen}
            onOpenChange={(open) => {
                if (!open) {
                    onClose()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-220">
                <CredenzaHeader>
                    <CredenzaTitle>{SHORTCUTS_MODAL_TITLE}</CredenzaTitle>
                    <CredenzaDescription>{SHORTCUTS_MODAL_DESCRIPTION}</CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody viewportClassName="flex flex-wrap gap-8">
                    <QuillShortcutTable title="Command mode" shortcuts={COMMAND_MODE_SHORTCUTS} />
                    <QuillShortcutTable title="Edit mode" shortcuts={EDIT_MODE_SHORTCUTS} />
                </CredenzaBody>
            </CredenzaContent>
        </Credenza>
    )
}
