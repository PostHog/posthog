import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { ServerSideWarning } from './ServerSideWarning'
import { SnippetProps } from './types'

export function PythonSnippet({ flagKey, variant, onCopy }: SnippetProps): JSX.Element {
    return (
        <>
            <CodeSnippet language={Language.Python} wrap compact onCopy={onCopy}>
                {`experiment_flag_value = posthog.get_feature_flag("${flagKey}", "user_distinct_id")

if experiment_flag_value == '${variant}':
    # Do something differently for this user
else:
    # It's a good idea to let control variant always be the default behaviour,
    # so if something goes wrong with flag evaluation, you don't break your app.
    pass`}
            </CodeSnippet>
            <ServerSideWarning />
        </>
    )
}
