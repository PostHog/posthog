import { LemonCheckbox, LemonInput, LemonTextArea } from '@posthog/lemon-ui'

import { LemonLabel } from 'lib/lemon-ui/LemonLabel'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'

export function NotebookAppSettings({
    layout,
    onChange,
}: {
    layout: NotebookAppLayoutApi
    onChange: (layout: NotebookAppLayoutApi) => void
}): JSX.Element {
    return (
        <>
            <LemonLabel>App title</LemonLabel>
            <LemonInput
                value={layout.title ?? ''}
                placeholder="Notebook title"
                onChange={(title) => onChange({ ...layout, title })}
                aria-label="App title"
            />
            <LemonLabel>Description</LemonLabel>
            <LemonTextArea
                value={layout.description ?? ''}
                onChange={(description) => onChange({ ...layout, description })}
                maxLength={2000}
                placeholder="What can people learn from this app?"
                aria-label="App description"
            />
            <LemonCheckbox
                label="Use full width"
                checked={!!layout.full_width}
                onChange={(full_width) => onChange({ ...layout, full_width })}
            />
            <p className="text-xs text-secondary">
                Publishing saves the layout, source cells, and default inputs. People need access to this notebook to
                open the app.
            </p>
        </>
    )
}
