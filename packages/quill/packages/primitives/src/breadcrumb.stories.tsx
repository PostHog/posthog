import type { Meta, StoryObj } from '@storybook/react'
import { FlagIcon, FolderIcon } from 'lucide-react'

import {
    Breadcrumb,
    BreadcrumbItem,
    BreadcrumbLink,
    BreadcrumbList,
    BreadcrumbPage,
    BreadcrumbSeparator,
    BreadcrumbText,
} from './breadcrumb'

const meta: Meta<typeof Breadcrumb> = {
    title: 'Primitives/Breadcrumb',
    component: Breadcrumb,
    tags: ['autodocs'],
}

export default meta
type Story = StoryObj<typeof meta>

/** A parent that links back, then the page the user is on. */
export const Default: Story = {
    render: () => (
        <Breadcrumb>
            <BreadcrumbList>
                <BreadcrumbItem>
                    <BreadcrumbLink>
                        <BreadcrumbText>Feature flags</BreadcrumbText>
                    </BreadcrumbLink>
                </BreadcrumbItem>
                <BreadcrumbSeparator />
                <BreadcrumbItem>
                    <BreadcrumbPage>new-onboarding-flow</BreadcrumbPage>
                </BreadcrumbItem>
            </BreadcrumbList>
        </Breadcrumb>
    ),
}

/**
 * Crumbs with icons, and a long trail in a narrow box. Every crumb shrinks, and each crumb's words sit in a
 * `BreadcrumbText`, so they truncate and the icons stay. Turn on `collapsed` and the `collapsible` crumb keeps only its
 * icon, while the other keeps its words.
 */
export const WithIcons: Story = {
    args: { collapsed: false },
    render: (args) => (
        <div className="w-80 rounded-md border border-dashed p-2">
            <Breadcrumb {...args}>
                <BreadcrumbList>
                    <BreadcrumbItem>
                        <BreadcrumbLink collapsible>
                            <FlagIcon />
                            <BreadcrumbText>Feature flags</BreadcrumbText>
                        </BreadcrumbLink>
                    </BreadcrumbItem>
                    <BreadcrumbSeparator />
                    <BreadcrumbItem>
                        <BreadcrumbLink>
                            <FolderIcon />
                            <BreadcrumbText>Onboarding experiments for the second half</BreadcrumbText>
                        </BreadcrumbLink>
                    </BreadcrumbItem>
                    <BreadcrumbSeparator />
                    <BreadcrumbItem>
                        <BreadcrumbPage>
                            <BreadcrumbText>new-onboarding-flow-with-a-long-key</BreadcrumbText>
                        </BreadcrumbPage>
                    </BreadcrumbItem>
                </BreadcrumbList>
            </Breadcrumb>
        </div>
    ),
}
