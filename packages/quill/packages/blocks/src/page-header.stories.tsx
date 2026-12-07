import type { Meta, StoryObj } from '@storybook/react'
import { CalendarIcon, ChevronsUpDownIcon, LayoutDashboardIcon, PlusIcon, RefreshCwIcon } from 'lucide-react'
import { useState } from 'react'

import {
    EditableText,
    SearchableMenubar,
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
    PageHeaderValues,
} from './page-header'

const meta: Meta<typeof PageHeader> = {
    title: 'Blocks/PageHeader',
    component: PageHeader,
    tags: ['autodocs'],
    parameters: { layout: 'fullscreen' },
}

export default meta
type Story = StoryObj<typeof meta>

const DASHBOARDS = [
    { value: 'growth', label: 'Weekly growth' },
    { value: 'revenue', label: 'Revenue' },
    { value: 'retention', label: 'Retention by plan' },
]

function DashboardHeader({ className }: { className?: string }): React.ReactElement {
    const [dashboard, setDashboard] = useState('growth')
    const [names, setNames] = useState<Record<string, string>>({})
    const [description, setDescription] = useState('How many teams signed up and stayed, week by week.')
    const [tab, setTab] = useState('overview')
    const [pinned, setPinned] = useState(false)
    const name = names[dashboard] ?? DASHBOARDS.find((item) => item.value === dashboard)?.label ?? ''

    return (
        <PageHeader className={className}>
            <PageHeaderTitleRow>
                <PageHeaderTitle>
                    <Breadcrumb>
                        <BreadcrumbList>
                            <BreadcrumbItem>
                                <BreadcrumbLink render={<a href="#dashboards" />}>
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
                                    render={<h1 />}
                                />
                            </BreadcrumbItem>
                        </BreadcrumbList>
                    </Breadcrumb>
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
                        emptyLabel="No dashboard matches"
                    />
                </PageHeaderTitle>
                <PageHeaderMenus>
                    <SearchableMenubar>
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
                    </SearchableMenubar>
                </PageHeaderMenus>
                <PageHeaderActions>
                    <Button variant="outline">Share</Button>
                    <Button variant="primary">Edit layout</Button>
                </PageHeaderActions>
            </PageHeaderTitleRow>
            <PageHeaderDescription>
                <EditableText
                    aria-label="Description"
                    size="sm"
                    value={description}
                    onSave={setDescription}
                    placeholder="Add a description"
                />
            </PageHeaderDescription>
            <PageHeaderTabRow>
                <PageHeaderTabs value={tab} onValueChange={(value: string) => setTab(value)}>
                    <TabsTrigger value="overview">Overview</TabsTrigger>
                    <TabsTrigger value="insights">Insights</TabsTrigger>
                    <TabsTrigger value="alerts">Alerts</TabsTrigger>
                    <TabsTrigger value="subscriptions">Subscriptions</TabsTrigger>
                    <TabsTrigger value="history">History</TabsTrigger>
                </PageHeaderTabs>
                <PageHeaderValues>
                    <Button variant="outline">
                        <CalendarIcon />
                        Last 7 days
                    </Button>
                </PageHeaderValues>
                <PageHeaderTabActions>
                    <PageHeaderAction label="Refresh" icon={<RefreshCwIcon />} />
                    <PageHeaderAction label="Add insight" icon={<PlusIcon />} />
                </PageHeaderTabActions>
            </PageHeaderTabRow>
        </PageHeader>
    )
}

/** A dashboard's header, with every part in use. */
export const Default: Story = {
    render: () => <DashboardHeader />,
}

const ANATOMY = [
    '[&_[data-slot^=page-header-]]:relative [&_[data-slot^=page-header-]]:outline-1 [&_[data-slot^=page-header-]]:-outline-offset-1 [&_[data-slot^=page-header-]]:outline-dashed [&_[data-slot^=page-header-]]:outline-info-foreground/60',
    '[&_[data-slot^=page-header-]]:after:pointer-events-none [&_[data-slot^=page-header-]]:after:absolute [&_[data-slot^=page-header-]]:after:-top-2 [&_[data-slot^=page-header-]]:after:start-1 [&_[data-slot^=page-header-]]:after:rounded-xs [&_[data-slot^=page-header-]]:after:bg-background [&_[data-slot^=page-header-]]:after:px-1 [&_[data-slot^=page-header-]]:after:text-[10px] [&_[data-slot^=page-header-]]:after:leading-4 [&_[data-slot^=page-header-]]:after:text-info-foreground',
    "[&_[data-slot=page-header-title-row]]:after:content-['TitleRow'] [&_[data-slot=page-header-title]]:after:content-['Title'] [&_[data-slot=page-header-menus]]:after:content-['Menus'] [&_[data-slot=page-header-actions]]:after:content-['Actions']",
    '[&_[data-slot=page-header-title-row]]:after:start-auto! [&_[data-slot=page-header-title-row]]:after:end-1',
    '[&_:is([data-slot=page-header-description],[data-slot=page-header-tab-row])]:after:start-auto! [&_:is([data-slot=page-header-description],[data-slot=page-header-tab-row])]:after:end-1 [&_:is([data-slot=page-header-description],[data-slot=page-header-tab-row])]:after:top-auto! [&_:is([data-slot=page-header-description],[data-slot=page-header-tab-row])]:after:-bottom-2',
    "[&_[data-slot=page-header-description]]:after:content-['Description'] [&_[data-slot=page-header-tab-row]]:after:content-['TabRow'] [&_[data-slot=page-header-tabs]]:after:content-['Tabs'] [&_[data-slot=page-header-values]]:after:content-['Values'] [&_[data-slot=page-header-tab-actions]]:after:content-['TabActions']",
].join(' ')

/** The parts, each outlined and named. Every part is a `PageHeader` export with that name after the prefix. */
export const Anatomy: Story = {
    render: () => (
        <div className="py-4">
            <DashboardHeader className={ANATOMY} />
        </div>
    ),
}

/**
 * The header folds by its own width. Below 768px a crumb keeps its icon and the menus fold into one "Menu". Below
 * 576px the title row keeps only its primary action, and the tab actions move into a ⋮ menu.
 */
export const Folds: Story = {
    render: () => (
        <div className="flex flex-col gap-6 p-4">
            {[
                { width: 720, className: 'w-180' },
                { width: 480, className: 'w-120' },
            ].map(({ width, className }) => (
                <div key={width} className="flex flex-col gap-1">
                    <span className="text-xs text-muted-foreground">{width}px</span>
                    <div className={`rounded-md border ${className}`}>
                        <DashboardHeader className="border-b-0" />
                    </div>
                </div>
            ))}
        </div>
    ),
}
