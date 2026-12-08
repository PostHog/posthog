import type { Meta, StoryObj } from '@storybook/react'
import { BellIcon, ChevronsUpDownIcon, LayoutDashboardIcon, PlusIcon, RefreshCwIcon } from 'lucide-react'
import { useState } from 'react'

import {
    EditableText,
    SearchableMenubarCheckboxItem,
    SearchableMenubarItem,
    SearchableMenubarMenu,
    SearchableMenubarSeparator,
    SearchableMenubarSub,
    SwitcherMenu,
} from '@posthog/quill-components'
import {
    Breadcrumb,
    BreadcrumbItem,
    BreadcrumbLink,
    BreadcrumbList,
    BreadcrumbSeparator,
    BreadcrumbText,
    Button,
    TabsTrigger,
} from '@posthog/quill-primitives'

import {
    PageHeader,
    PageHeaderAction,
    PageHeaderActions,
    PageHeaderDescription,
    PageHeaderMenus,
    PageHeaderTabActions,
    PageHeaderTabRow,
    PageHeaderTabs,
    PageHeaderTitle,
    PageHeaderTitleRow,
} from './page-header'

const meta: Meta<typeof PageHeader> = {
    title: 'Blocks/PageHeader',
    component: PageHeader,
    tags: ['autodocs'],
    parameters: { layout: 'fullscreen' },
}

export default meta

const DASHBOARDS = [
    { value: 'growth', label: 'Weekly growth' },
    { value: 'revenue', label: 'Revenue' },
    { value: 'retention', label: 'Retention by plan' },
]

const TAB_ACTIONS = [
    { label: 'Refresh', icon: <RefreshCwIcon /> },
    { label: 'Add insight', icon: <PlusIcon /> },
    { label: 'Subscribe', icon: <BellIcon /> },
]

interface DashboardHeaderOptions {
    name: string
    description: boolean
    switcher: boolean
    menus: boolean
    secondaryAction: boolean
    primaryAction: boolean
    tabs: boolean
    tabActions: number
}

const ALL_PARTS: DashboardHeaderOptions = {
    name: 'Weekly growth',
    description: true,
    switcher: true,
    menus: true,
    secondaryAction: true,
    primaryAction: true,
    tabs: true,
    tabActions: 2,
}

function DashboardHeader({
    className,
    ...options
}: Partial<DashboardHeaderOptions> & { className?: string }): React.ReactElement {
    const parts = { ...ALL_PARTS, ...options }
    const [dashboard, setDashboard] = useState('growth')
    const [names, setNames] = useState<Record<string, string>>({})
    const [description, setDescription] = useState('How many teams signed up and stayed, week by week.')
    const [tab, setTab] = useState('overview')
    const [pinned, setPinned] = useState(false)
    const label = DASHBOARDS.find((item) => item.value === dashboard)?.label ?? ''
    const name = names[dashboard] ?? (dashboard === 'growth' ? parts.name : label)

    return (
        <PageHeader className={className}>
            <PageHeaderTitleRow>
                <PageHeaderTitle>
                    <Breadcrumb>
                        <BreadcrumbList>
                            <BreadcrumbItem>
                                <BreadcrumbLink collapsible>
                                    <LayoutDashboardIcon />
                                    <BreadcrumbText>Dashboards</BreadcrumbText>
                                </BreadcrumbLink>
                            </BreadcrumbItem>
                            <BreadcrumbSeparator />
                            <BreadcrumbItem>
                                <EditableText
                                    aria-label="Name"
                                    value={name}
                                    onSave={(next) => setNames({ ...names, [dashboard]: next })}
                                    render={<h1 aria-current="page" />}
                                />
                            </BreadcrumbItem>
                        </BreadcrumbList>
                    </Breadcrumb>
                    {parts.switcher && (
                        <SwitcherMenu
                            trigger={
                                <Button size="icon-sm" aria-label="Switch dashboard">
                                    <ChevronsUpDownIcon />
                                </Button>
                            }
                            groups={[{ label: 'Dashboards', items: DASHBOARDS }]}
                            actions={[{ value: 'new', label: 'New dashboard', icon: <PlusIcon />, onSelect: () => {} }]}
                            value={dashboard}
                            onSelect={setDashboard}
                            searchPlaceholder="Search dashboards"
                            emptyText="No dashboard matches"
                        />
                    )}
                </PageHeaderTitle>
                {parts.menus && (
                    <PageHeaderMenus>
                        <SearchableMenubarMenu label="File">
                            <SearchableMenubarItem>Duplicate</SearchableMenubarItem>
                            <SearchableMenubarSub label="Export">
                                <SearchableMenubarItem>PNG</SearchableMenubarItem>
                                <SearchableMenubarItem>CSV</SearchableMenubarItem>
                            </SearchableMenubarSub>
                            <SearchableMenubarSeparator />
                            <SearchableMenubarItem variant="destructive">Delete dashboard</SearchableMenubarItem>
                        </SearchableMenubarMenu>
                        <SearchableMenubarMenu label="Edit">
                            <SearchableMenubarItem>Share</SearchableMenubarItem>
                            <SearchableMenubarCheckboxItem checked={pinned} onCheckedChange={setPinned}>
                                Pinned
                            </SearchableMenubarCheckboxItem>
                        </SearchableMenubarMenu>
                    </PageHeaderMenus>
                )}
                {(parts.secondaryAction || parts.primaryAction) && (
                    <PageHeaderActions>
                        {parts.secondaryAction && <Button variant="outline">Share</Button>}
                        {parts.primaryAction && <Button variant="primary">Edit layout</Button>}
                    </PageHeaderActions>
                )}
            </PageHeaderTitleRow>
            {parts.description && (
                <PageHeaderDescription>
                    <EditableText
                        aria-label="Description"
                        size="sm"
                        value={description}
                        onSave={setDescription}
                        placeholder="Add a description"
                    />
                </PageHeaderDescription>
            )}
            {parts.tabs && (
                <PageHeaderTabRow>
                    <PageHeaderTabs value={tab} onValueChange={(value: string) => setTab(value)}>
                        <TabsTrigger value="overview">Overview</TabsTrigger>
                        <TabsTrigger value="insights">Insights</TabsTrigger>
                        <TabsTrigger value="alerts">Alerts</TabsTrigger>
                        <TabsTrigger value="subscriptions">Subscriptions</TabsTrigger>
                        <TabsTrigger value="history">History</TabsTrigger>
                    </PageHeaderTabs>
                    {parts.tabActions > 0 && (
                        <PageHeaderTabActions>
                            {TAB_ACTIONS.slice(0, parts.tabActions).map((action) => (
                                <PageHeaderAction key={action.label} label={action.label} icon={action.icon} />
                            ))}
                        </PageHeaderTabActions>
                    )}
                </PageHeaderTabRow>
            )}
        </PageHeader>
    )
}

const WIDTHS = {
    'Full width': 'w-full',
    '1024px': 'w-256',
    '720px': 'w-180',
    '480px': 'w-120',
    '360px': 'w-90',
}

type PlaygroundArgs = DashboardHeaderOptions & { width: keyof typeof WIDTHS }

/** A dashboard's header. Use the controls to drop parts and change the width; it folds below 768px and 576px. */
export const Default: StoryObj<PlaygroundArgs> = {
    args: { ...ALL_PARTS, width: 'Full width' },
    argTypes: {
        width: { control: 'select', options: Object.keys(WIDTHS) },
        tabActions: { control: { type: 'range', min: 0, max: TAB_ACTIONS.length, step: 1 } },
    },
    render: ({ width, ...options }) => (
        <div className={`max-w-full border-e ${WIDTHS[width]}`}>
            <DashboardHeader {...options} />
        </div>
    ),
}

/**
 * The header folds by its own width. Below 768px the menus fold into one "Menu". Below 576px the title row keeps only
 * its primary action beside an icon-only "Menu", and the tab actions move into a ⋮ menu.
 */
export const Folds: StoryObj<typeof meta> = {
    render: () => (
        <div className="flex flex-col gap-6 p-4">
            {[
                { label: 'Full width', className: 'w-full' },
                { label: '720px', className: 'w-180' },
                { label: '480px', className: 'w-120' },
            ].map(({ label, className }) => (
                <div key={label} className="flex flex-col gap-1">
                    <span className="text-xs text-muted-foreground">{label}</span>
                    <div className={`rounded-md border ${className}`}>
                        <DashboardHeader className="border-b-0" />
                    </div>
                </div>
            ))}
        </div>
    ),
}
