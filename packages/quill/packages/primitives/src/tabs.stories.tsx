import type { Meta, StoryObj } from '@storybook/react'
import { Info } from 'lucide-react'

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from './card'
import { Tabs, TabsContent, TabsList, TabsTrigger } from './tabs'
import { TabsScroller } from './tabs-scroller'

const meta = {
    title: 'Primitives/Tabs',
    component: Tabs,
    tags: ['autodocs'],
} satisfies Meta<typeof Tabs>

export default meta
type Story = StoryObj<typeof meta>

export const Default: Story = {
    render: () => {
        return (
            <Tabs defaultValue="overview" className="w-[400px]">
                <TabsList>
                    <TabsTrigger value="overview">Overview</TabsTrigger>
                    <TabsTrigger value="analytics">Analytics</TabsTrigger>
                    <TabsTrigger value="reports">Reports</TabsTrigger>
                    <TabsTrigger value="settings">Settings</TabsTrigger>
                </TabsList>
                <TabsContent value="overview">
                    <Card>
                        <CardHeader>
                            <CardTitle>Overview</CardTitle>
                            <CardDescription>
                                View your key metrics and recent project activity. Track progress across all your active
                                projects.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="text-sm text-muted-foreground">
                            You have 12 active projects and 3 pending tasks.
                        </CardContent>
                    </Card>
                </TabsContent>
                <TabsContent value="analytics">
                    <Card>
                        <CardHeader>
                            <CardTitle>Analytics</CardTitle>
                            <CardDescription>
                                Track performance and user engagement metrics. Monitor trends and identify growth
                                opportunities.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="text-sm text-muted-foreground">
                            Page views are up 25% compared to last month.
                        </CardContent>
                    </Card>
                </TabsContent>
                <TabsContent value="reports">
                    <Card>
                        <CardHeader>
                            <CardTitle>Reports</CardTitle>
                            <CardDescription>
                                Generate and download your detailed reports. Export data in multiple formats for
                                analysis.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="text-sm text-muted-foreground">
                            You have 5 reports ready and available to export.
                        </CardContent>
                    </Card>
                </TabsContent>
                <TabsContent value="settings">
                    <Card>
                        <CardHeader>
                            <CardTitle>Settings</CardTitle>
                            <CardDescription>
                                Manage your account preferences and options. Customize your experience to fit your
                                needs.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="text-sm text-muted-foreground">
                            Configure notifications, security, and themes.
                        </CardContent>
                    </Card>
                </TabsContent>
            </Tabs>
        )
    },
} satisfies Story

export const Vertical: Story = {
    render: () => {
        return (
            <Tabs defaultValue="overview" orientation="vertical">
                <TabsList>
                    <TabsTrigger value="overview">Overview</TabsTrigger>
                    <TabsTrigger value="analytics">Analytics</TabsTrigger>
                    <TabsTrigger value="reports">Reports</TabsTrigger>
                    <TabsTrigger value="settings">Settings</TabsTrigger>
                </TabsList>
            </Tabs>
        )
    },
} satisfies Story

export const Line: Story = {
    render: () => {
        return (
            <Tabs defaultValue="overview" className="w-[400px]">
                <TabsList variant="line">
                    <TabsTrigger value="overview">
                        Overview
                        <Info />
                    </TabsTrigger>
                    <TabsTrigger value="analytics">Analytics</TabsTrigger>
                    <TabsTrigger value="reports">Reports</TabsTrigger>
                    <TabsTrigger value="settings">Settings</TabsTrigger>
                </TabsList>
                <TabsContent value="overview">
                    <Card>
                        <CardHeader>
                            <CardTitle>Overview</CardTitle>
                            <CardDescription>
                                View your key metrics and recent project activity. Track progress across all your active
                                projects.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="text-sm text-muted-foreground">
                            You have 12 active projects and 3 pending tasks.
                        </CardContent>
                    </Card>
                </TabsContent>
                <TabsContent value="analytics">
                    <Card>
                        <CardHeader>
                            <CardTitle>Analytics</CardTitle>
                            <CardDescription>
                                Track performance and user engagement metrics. Monitor trends and identify growth
                                opportunities.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="text-sm text-muted-foreground">
                            Page views are up 25% compared to last month.
                        </CardContent>
                    </Card>
                </TabsContent>
                <TabsContent value="reports">
                    <Card>
                        <CardHeader>
                            <CardTitle>Reports</CardTitle>
                            <CardDescription>
                                Generate and download your detailed reports. Export data in multiple formats for
                                analysis.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="text-sm text-muted-foreground">
                            You have 5 reports ready and available to export.
                        </CardContent>
                    </Card>
                </TabsContent>
                <TabsContent value="settings">
                    <Card>
                        <CardHeader>
                            <CardTitle>Settings</CardTitle>
                            <CardDescription>
                                Manage your account preferences and options. Customize your experience to fit your
                                needs.
                            </CardDescription>
                        </CardHeader>
                        <CardContent className="text-sm text-muted-foreground">
                            Configure notifications, security, and themes.
                        </CardContent>
                    </Card>
                </TabsContent>
            </Tabs>
        )
    },
} satisfies Story

const MANY_TABS = ['Overview', 'Usage', 'Variants', 'Projects', 'Schedule', 'Permissions', 'Feedback', 'History']

/**
 * More tabs than the space holds. `TabsScroller` scrolls the list sideways, shows an arrow at each edge with more
 * tabs past it, and keeps the selected tab in view.
 */
export const Scrolling = {
    render: () => {
        return (
            <div className="w-80 rounded-md border border-dashed px-2">
                <Tabs defaultValue="Permissions">
                    <TabsScroller>
                        <TabsList variant="line">
                            {MANY_TABS.map((tab) => (
                                <TabsTrigger key={tab} value={tab}>
                                    {tab}
                                </TabsTrigger>
                            ))}
                        </TabsList>
                    </TabsScroller>
                </Tabs>
            </div>
        )
    },
} satisfies Story
