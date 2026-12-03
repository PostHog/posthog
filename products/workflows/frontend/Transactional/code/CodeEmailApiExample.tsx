import { SendFromCodeSnippet } from '../sendFromCode/SendFromCodeSnippet'

export function CodeEmailApiExample({ templateKey }: { templateKey: string }): JSX.Element {
    return (
        <div className="flex flex-col gap-2 max-w-200" data-attr="code-email-api-example">
            <p className="m-0">
                Every send with the key <code className="break-all">{templateKey}</code> lands on this email. Your code
                sends the subject and the content each time.
            </p>
            <p className="m-0">
                A send with the same idempotency key within 7 days returns the first send's message ID instead of
                sending the email again.
            </p>
            <SendFromCodeSnippet from={null} templateKey={templateKey} surface="code_email" />
        </div>
    )
}
