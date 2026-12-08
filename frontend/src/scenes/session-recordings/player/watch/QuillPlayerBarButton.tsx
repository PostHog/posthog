import { Button, type ButtonProps } from '@posthog/quill'

export function QuillPlayerBarButton({ size = 'icon-sm', ...props }: ButtonProps): JSX.Element {
    return (
        <span data-quill className="flex items-center text-foreground">
            <Button size={size} {...props} />
        </span>
    )
}
