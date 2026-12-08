import type { Meta, StoryObj } from '@storybook/react'

import {
    Button,
    Field,
    FieldDescription,
    FieldLabel,
    Input,
    Tabs,
    TabsContent,
    TabsList,
    TabsTrigger,
} from '@posthog/quill-primitives'

import {
    Credenza,
    CredenzaBody,
    CredenzaClose,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    CredenzaTrigger,
} from './credenza'

const meta = {
    title: 'Components/Credenza',
    component: Credenza,
    tags: ['autodocs'],
} satisfies Meta<typeof Credenza>

export default meta
type Story = StoryObj<typeof meta>

// Resize the canvas below 768px to see the drawer.
export const Default: Story = {
    render: () => (
        <Credenza>
            <CredenzaTrigger render={<Button variant="outline" />}>Rename dashboard</CredenzaTrigger>
            <CredenzaContent>
                <CredenzaHeader>
                    <CredenzaTitle>Rename dashboard</CredenzaTitle>
                    <CredenzaDescription>Everyone in the project sees the new name.</CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody>
                    <Field>
                        <FieldLabel htmlFor="credenza-name">Name</FieldLabel>
                        <Input id="credenza-name" defaultValue="Weekly growth" />
                        <FieldDescription>Up to 400 characters.</FieldDescription>
                    </Field>
                </CredenzaBody>
                <CredenzaFooter>
                    <CredenzaClose render={<Button variant="outline" />}>Cancel</CredenzaClose>
                    <Button variant="primary">Save</Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    ),
} satisfies Story

const SECTIONS = Array.from({ length: 12 }, (_, index) => index + 1)

export const ScrollableContent: Story = {
    render: () => (
        <Credenza defaultOpen>
            <CredenzaTrigger render={<Button variant="outline" />}>Read changelog</CredenzaTrigger>
            <CredenzaContent>
                <CredenzaHeader>
                    <CredenzaTitle>Changelog</CredenzaTitle>
                    <CredenzaDescription>What changed in the last 12 releases.</CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody>
                    <div className="flex flex-col gap-3">
                        {SECTIONS.map((section) => (
                            <p key={section}>
                                Release {section} makes insights load faster, fixes the date picker on small screens,
                                and adds keyboard shortcuts to the dashboard toolbar.
                            </p>
                        ))}
                    </div>
                </CredenzaBody>
                <CredenzaFooter>
                    <CredenzaClose render={<Button variant="outline" />}>Close</CredenzaClose>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    ),
} satisfies Story

// The tab bar sits between the header and the body, so it stays put while the body scrolls.
// Resize the canvas below 768px to see the drawer, which keeps its header spacing.
export const WithTabs: Story = {
    render: () => (
        <Credenza defaultOpen>
            <CredenzaTrigger render={<Button variant="outline" />}>Dashboard settings</CredenzaTrigger>
            <CredenzaContent>
                <CredenzaHeader>
                    <CredenzaTitle>Dashboard settings</CredenzaTitle>
                </CredenzaHeader>
                <Tabs defaultValue="general" className="flex min-h-0 flex-1 flex-col">
                    <div className="border-b px-1.5 md:-mt-2">
                        <TabsList variant="line">
                            <TabsTrigger value="general">General</TabsTrigger>
                            <TabsTrigger value="changelog">Changelog</TabsTrigger>
                        </TabsList>
                    </div>
                    <CredenzaBody className="min-h-0 flex-1">
                        <TabsContent value="general">
                            <Field>
                                <FieldLabel htmlFor="credenza-tabs-name">Name</FieldLabel>
                                <Input id="credenza-tabs-name" defaultValue="Weekly growth" />
                            </Field>
                        </TabsContent>
                        <TabsContent value="changelog">
                            <div className="flex flex-col gap-3">
                                {SECTIONS.map((section) => (
                                    <p key={section}>
                                        Release {section} makes insights load faster, fixes the date picker on small
                                        screens, and adds keyboard shortcuts to the dashboard toolbar.
                                    </p>
                                ))}
                            </div>
                        </TabsContent>
                    </CredenzaBody>
                </Tabs>
                <CredenzaFooter>
                    <CredenzaClose render={<Button variant="outline" />}>Done</CredenzaClose>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    ),
} satisfies Story
