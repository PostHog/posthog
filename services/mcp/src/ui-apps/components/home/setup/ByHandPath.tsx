import { Collapsible, CollapsibleContent, CollapsibleTrigger, Text } from '@posthog/quill'

import { type HomeTrack, trackAction } from '../track'
import { CopyableText } from './CopyableText'

export function ByHandPath({ snippet, track }: { snippet: string; track: HomeTrack }): JSX.Element {
    return (
        <Collapsible variant="folder">
            <CollapsibleTrigger>Install by hand</CollapsibleTrigger>
            <CollapsibleContent>
                <div className="flex flex-col gap-2 pt-2">
                    <Text size="sm" variant="muted">
                        Paste this snippet into the &lt;head&gt; of your site. It includes your project token.
                    </Text>
                    <CopyableText
                        text={snippet}
                        label="PostHog snippet"
                        copyLabel="Copy snippet"
                        rows={8}
                        onCopy={(copied) => trackAction(track, 'copy_snippet', { copied })}
                    />
                </div>
            </CollapsibleContent>
        </Collapsible>
    )
}
