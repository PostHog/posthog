import type { Meta, StoryObj } from '@storybook/react'
import { ChevronsUpDownIcon, PlusIcon } from 'lucide-react'
import { useState } from 'react'

import { Button } from '@posthog/quill-primitives'

import { SwitcherMenu, type SwitcherMenuGroup } from './switcher-menu'

const meta: Meta<typeof SwitcherMenu> = {
    title: 'Components/SwitcherMenu',
    component: SwitcherMenu,
    tags: ['autodocs'],
}

export default meta
type Story = StoryObj<typeof meta>

const GROUPS: SwitcherMenuGroup[] = [
    {
        label: 'Recent',
        items: [
            { value: 'web', label: 'Marketing site' },
            { value: 'app', label: 'Mobile app', description: 'Production' },
        ],
    },
    {
        label: 'All projects',
        items: [
            { value: 'api', label: 'Public API' },
            { value: 'docs', label: 'Docs' },
            { value: 'old', label: 'Old dashboard', disabledReason: 'You have no access to this project' },
        ],
    },
]

/** Type to filter the items. The actions at the end stay while searching. */
export const Default: Story = {
    render: () => {
        const [value, setValue] = useState('web')
        const current = GROUPS.flatMap((group) => group.items).find((item) => item.value === value)
        return (
            <SwitcherMenu
                trigger={
                    <Button variant="outline" aria-label="Switch project">
                        {current?.label}
                        <ChevronsUpDownIcon />
                    </Button>
                }
                groups={GROUPS}
                actions={[{ value: 'new', label: 'New project', icon: <PlusIcon />, onSelect: () => {} }]}
                value={value}
                onSelect={setValue}
                searchPlaceholder="Search projects"
                emptyText="No project matches"
            />
        )
    },
}
