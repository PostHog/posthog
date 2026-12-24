import type { Meta, StoryObj } from '@storybook/react'
import {
    BoldIcon,
    ChevronDownIcon,
    ImageIcon,
    ItalicIcon,
    LinkIcon,
    ListIcon,
    LockIcon,
    Maximize2Icon,
    PaperclipIcon,
    SendHorizontalIcon,
    SmileIcon,
} from 'lucide-react'
import * as React from 'react'

import {
    ButtonGroup,
    ButtonGroupSeparator,
    Checkbox,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    InputGroupTextarea,
    Switch,
    ToolbarButton,
    ToolbarGroup,
    ToolbarSeparator,
    TooltipProvider,
} from '@posthog/quill-primitives'

import {
    Composer,
    ComposerFooter,
    ComposerFooterEnd,
    ComposerFooterStart,
    ComposerHeader,
    ComposerInput,
    ComposerToolbar,
    ComposerToolbarEnd,
    type ComposerTone,
} from './composer'

const meta = {
    title: 'Components/Composer',
    component: Composer,
    tags: ['autodocs'],
    decorators: [
        (Story) => (
            <TooltipProvider>
                <div className="w-full max-w-2xl">
                    <Story />
                </div>
            </TooltipProvider>
        ),
    ],
} satisfies Meta<typeof Composer>

export default meta
type Story = StoryObj<typeof meta>

function ReplyComposer({ initialPrivate = false, initialDraft = false }): JSX.Element {
    const [isPrivate, setIsPrivate] = React.useState(initialPrivate)
    const [draftMode, setDraftMode] = React.useState(initialDraft)
    const [bold, setBold] = React.useState(false)
    const [italic, setItalic] = React.useState(true)
    const [list, setList] = React.useState(false)
    const tone: ComposerTone = isPrivate ? 'warning' : draftMode ? 'success' : 'default'
    const verb = isPrivate ? 'Attach' : 'Send'

    return (
        <Composer>
            <ComposerInput tone={tone}>
                <ComposerHeader>
                    <span className="font-semibold">{isPrivate ? 'Private note' : 'Reply by email'}</span>
                    <span className="truncate text-muted-foreground">
                        {isPrivate ? 'Only your team will see this' : 'ada@example.com'}
                    </span>
                </ComposerHeader>
                <ComposerToolbar placement="top" aria-label="Formatting">
                    <ToolbarButton size="icon" aria-label="Bold" tooltip="Bold" pressed={bold} onClick={() => setBold(!bold)}>
                        <BoldIcon />
                    </ToolbarButton>
                    <ToolbarButton
                        size="icon"
                        aria-label="Italic"
                        tooltip="Italic"
                        pressed={italic}
                        onClick={() => setItalic(!italic)}
                    >
                        <ItalicIcon />
                    </ToolbarButton>
                    <ToolbarSeparator />
                    <ToolbarButton size="icon" aria-label="Add link" tooltip="Add link">
                        <LinkIcon />
                    </ToolbarButton>
                    <ToolbarButton
                        size="icon"
                        aria-label="Bullet list"
                        tooltip="Bullet list"
                        pressed={list}
                        onClick={() => setList(!list)}
                    >
                        <ListIcon />
                    </ToolbarButton>
                </ComposerToolbar>
                <InputGroupTextarea
                    aria-label="Message"
                    placeholder={isPrivate ? 'Type your private note…' : 'Reply by email…'}
                    rows={3}
                />
                <ComposerToolbar aria-label="Message actions">
                    <ToolbarButton size="icon" aria-label="Add image" tooltip="Add image">
                        <ImageIcon />
                    </ToolbarButton>
                    <ToolbarButton size="icon" aria-label="Attach a file" tooltip="Attach a file">
                        <PaperclipIcon />
                    </ToolbarButton>
                    <ToolbarButton size="icon" aria-label="Add emoji" tooltip="Add emoji">
                        <SmileIcon />
                    </ToolbarButton>
                    <ComposerToolbarEnd>
                        <ToolbarButton size="icon" aria-label="Expand editor" tooltip="Expand editor">
                            <Maximize2Icon />
                        </ToolbarButton>
                        <DropdownMenu>
                            <ToolbarGroup render={<ButtonGroup />}>
                                <ToolbarButton variant="primary">
                                    <SendHorizontalIcon />
                                    {verb}
                                </ToolbarButton>
                                <ButtonGroupSeparator />
                                <DropdownMenuTrigger
                                    render={
                                        <ToolbarButton
                                            variant="primary"
                                            size="icon"
                                            aria-label={`${verb} and set ticket status`}
                                            tooltip={`${verb} and set ticket status`}
                                        />
                                    }
                                >
                                    <ChevronDownIcon />
                                </DropdownMenuTrigger>
                            </ToolbarGroup>
                            <DropdownMenuContent side="top" align="end">
                                <DropdownMenuItem>{verb} and set pending</DropdownMenuItem>
                                <DropdownMenuItem>{verb} and set resolved</DropdownMenuItem>
                            </DropdownMenuContent>
                        </DropdownMenu>
                    </ComposerToolbarEnd>
                </ComposerToolbar>
            </ComposerInput>
            <ComposerFooter>
                <ComposerFooterStart>
                    <Checkbox checked={isPrivate} onCheckedChange={setIsPrivate}>
                        <span className="inline-flex items-center gap-1">
                            <LockIcon className="size-3.5" />
                            Attach as private note
                        </span>
                    </Checkbox>
                </ComposerFooterStart>
                <ComposerFooterEnd>
                    <Switch
                        checked={draftMode}
                        onCheckedChange={setDraftMode}
                        disabledReason={isPrivate ? 'Draft mode has no effect on private notes' : undefined}
                    >
                        Draft mode
                    </Switch>
                </ComposerFooterEnd>
            </ComposerFooter>
        </Composer>
    )
}

export const Default: Story = {
    render: () => <ReplyComposer />,
}

export const PrivateNote: Story = {
    render: () => <ReplyComposer initialPrivate />,
}

export const DraftMode: Story = {
    render: () => <ReplyComposer initialDraft />,
}
