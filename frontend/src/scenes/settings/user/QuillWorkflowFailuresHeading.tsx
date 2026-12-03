import { Heading, Text } from '@posthog/quill'

import { WORKFLOW_FAILURES_DESCRIPTION } from './emailPreferencesCopy'

export function QuillWorkflowFailuresHeading(): JSX.Element {
    return (
        <div className="flex flex-col gap-1">
            <Heading size="sm" render={<h3 className="m-0" />}>
                Workflow failures
            </Heading>
            <Text size="xs" variant="muted" className="m-0">
                {WORKFLOW_FAILURES_DESCRIPTION}
            </Text>
        </div>
    )
}
