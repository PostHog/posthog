import type { Meta, StoryObj } from '@storybook/react'
import { useState } from 'react'

import { EditableText } from './editable-text'

const meta: Meta<typeof EditableText> = {
    title: 'Components/EditableText',
    component: EditableText,
    tags: ['autodocs'],
}

export default meta
type Story = StoryObj<typeof meta>

/** A page name and the description under it. Click either to edit it, then press Enter to save or Escape to cancel. */
export const Default: Story = {
    render: () => {
        const [name, setName] = useState('Weekly growth')
        const [description, setDescription] = useState('')
        return (
            <div className="flex flex-col gap-0.5">
                <EditableText aria-label="Name" value={name} onSave={setName} render={<h1 />} />
                <EditableText
                    aria-label="Description"
                    size="sm"
                    value={description}
                    onSave={setDescription}
                    placeholder="Add a description"
                />
            </div>
        )
    },
}

/** Without `onSave` the text is read-only. A disabled reason keeps it closed and says why on hover. */
export const States: Story = {
    render: () => (
        <div className="flex flex-col gap-2">
            <EditableText aria-label="Name" value="Read-only name" />
            <EditableText
                aria-label="Name"
                value="Generating a name"
                onSave={() => {}}
                disabledReason="Finish generating before editing"
            />
            <EditableText
                aria-label="Name"
                value="A name long enough to reach the width limit and truncate"
                onSave={() => {}}
            />
        </div>
    ),
}
