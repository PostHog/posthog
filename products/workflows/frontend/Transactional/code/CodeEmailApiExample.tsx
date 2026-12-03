import { useId, useState } from 'react'

import { IconChevronDown, IconChevronRight } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { SendFromCodeAgentPrompt } from '../sendFromCode/SendFromCodeAgentPrompt'
import { SendFromCodeSnippet } from '../sendFromCode/SendFromCodeSnippet'

export function CodeEmailApiExample({ templateKey }: { templateKey: string }): JSX.Element {
    const [codeShown, setCodeShown] = useState(false)
    const codeId = useId()

    return (
        <div className="flex flex-col gap-4 max-w-200" data-attr="code-email-api-example">
            <p className="m-0">
                Every send with the key <code className="break-all">{templateKey}</code> lands on this email. Your code
                sends the subject and the content each time.
            </p>
            <SendFromCodeAgentPrompt from={null} templateKey={templateKey} surface="code_email" />
            <div className="flex flex-col gap-2 border-t pt-3">
                <LemonButton
                    type="tertiary"
                    size="small"
                    className="self-start"
                    icon={codeShown ? <IconChevronDown /> : <IconChevronRight />}
                    onClick={() => setCodeShown(!codeShown)}
                    aria-expanded={codeShown}
                    aria-controls={codeShown ? codeId : undefined}
                    data-attr="code-email-show-code"
                >
                    {codeShown ? 'Hide the code' : 'Write the code yourself'}
                </LemonButton>
                {codeShown ? (
                    <div id={codeId} className="flex flex-col gap-2">
                        <p className="m-0 text-sm text-secondary">
                            Repeating a send with the same idempotency key and the same content within 7 days returns
                            the first send's message ID instead of sending the email again.
                        </p>
                        <SendFromCodeSnippet from={null} templateKey={templateKey} surface="code_email" />
                    </div>
                ) : null}
            </div>
        </div>
    )
}
