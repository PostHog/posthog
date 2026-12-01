export interface SnippetProps {
    flagKey: string
    variant: string
    /** Called when the implementation snippet reaches the clipboard. */
    onCopy?: () => void
    /** Called when the "Test that it works" snippet reaches the clipboard. Only the JavaScript snippet has one. */
    onTestCopy?: () => void
}

export interface PromptSnippetProps {
    flagKey: string
    /** Called when the snippet reaches the clipboard. */
    onCopy?: () => void
}
