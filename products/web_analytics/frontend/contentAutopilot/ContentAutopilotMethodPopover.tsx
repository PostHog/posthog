import { IconExternal, IconInfo } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

const HOW_CHECKS_WORK_URL = 'https://posthog.com/docs/web-analytics/ai-visibility/how-checks-work'

export const ContentAutopilotMethodPopover = (): JSX.Element => (
    <Popover>
        <PopoverTrigger render={<Button variant="outline" data-attr="content-autopilot-method-open" />}>
            <IconInfo />
            How we measure this
        </PopoverTrigger>
        <PopoverContent align="end" className="w-96 max-w-[calc(100vw-2rem)] gap-2">
            <Text size="sm" render={<p />}>
                We send your active prompts to each engine you turned on, on the schedule set in Settings. Engines with
                web search can look the question up before they answer. Each answer is one check.
            </Text>
            <Text size="sm" render={<p />}>
                Visibility is the share of answers that name your brand or link to your site. Cited counts only the
                answers that link to it.
            </Text>
            <Text size="sm" render={<p />}>
                On the Overview, your brand counts as named when an answer has your domain's name, such as posthog for
                posthog.com. On Rankings, every brand counts when an answer names it, one of its other names or its
                domain, or links to its site. Failed checks are left out of every share.
            </Text>
            <Text size="sm" variant="muted" render={<p />}>
                An answer you get in the ChatGPT or Claude app can differ, because the app uses your memory, history and
                location.
            </Text>
            <Button
                variant="link-foreground"
                size="sm"
                left
                nativeButton={false}
                className="self-start px-0"
                render={<LinkPrimitive to={HOW_CHECKS_WORK_URL} target="_blank" />}
                data-attr="content-autopilot-method-docs"
            >
                Read how checks work
                <IconExternal />
            </Button>
        </PopoverContent>
    </Popover>
)
