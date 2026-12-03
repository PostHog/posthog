import { useNotebookJupyterCommands, useNotebookJupyterStoreValue } from 'lib/components/MarkdownNotebook/jupyterMode'
import { KeyboardShortcut } from 'lib/lemon-ui/KeyboardShortcut/KeyboardShortcut'
import { LemonModal } from 'lib/lemon-ui/LemonModal'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import {
    COMMAND_MODE_SHORTCUTS,
    EDIT_MODE_SHORTCUTS,
    NotebookJupyterShortcut,
    SHORTCUTS_MODAL_DESCRIPTION,
    SHORTCUTS_MODAL_TITLE,
} from './notebookJupyterShortcuts'
import { QuillNotebookJupyterShortcutsModal } from './QuillNotebookJupyterShortcutsModal'

function ShortcutTable({ title, shortcuts }: { title: string; shortcuts: NotebookJupyterShortcut[] }): JSX.Element {
    return (
        <div className="flex-1 min-w-60">
            <h4 className="mb-2">{title}</h4>
            <table className="w-full text-sm">
                <tbody>
                    {shortcuts.map((shortcut) => (
                        <tr key={shortcut.description}>
                            <td className="py-1 pr-4 whitespace-nowrap">
                                {shortcut.keys.map((keys, index) => (
                                    <span key={index}>
                                        {index > 0 ? (
                                            <span className="mx-1 text-secondary">
                                                {shortcut.sequence ? ',' : 'or'}
                                            </span>
                                        ) : null}
                                        <KeyboardShortcut
                                            preserveOrder
                                            {...Object.fromEntries(keys.map((key) => [key, true]))}
                                        />
                                    </span>
                                ))}
                            </td>
                            <td className="py-1 text-secondary">{shortcut.description}</td>
                        </tr>
                    ))}
                </tbody>
            </table>
        </div>
    )
}

export function NotebookJupyterShortcutsModal(): JSX.Element | null {
    const jupyter = useNotebookJupyterCommands()
    const isOpen = useNotebookJupyterStoreValue((state) => state.shortcutsOpen)
    const quillSurface = useQuillSurface()

    if (!jupyter) {
        return null
    }

    if (quillSurface) {
        return (
            <QuillNotebookJupyterShortcutsModal isOpen={isOpen} onClose={() => jupyter.store.setShortcutsOpen(false)} />
        )
    }

    return (
        <LemonModal
            isOpen={isOpen}
            onClose={() => jupyter.store.setShortcutsOpen(false)}
            title={SHORTCUTS_MODAL_TITLE}
            description={SHORTCUTS_MODAL_DESCRIPTION}
            width={880}
        >
            <div className="flex flex-wrap gap-8">
                <ShortcutTable title="Command mode" shortcuts={COMMAND_MODE_SHORTCUTS} />
                <ShortcutTable title="Edit mode" shortcuts={EDIT_MODE_SHORTCUTS} />
            </div>
        </LemonModal>
    )
}
