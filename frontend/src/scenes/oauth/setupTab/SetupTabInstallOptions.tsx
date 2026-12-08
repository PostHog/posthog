import { useActions, useValues } from 'kea'

import { IconCheck, IconChevronDown, IconCopy, IconGithub, IconGlobe } from '@posthog/icons'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { cn } from 'lib/utils/css-classes'

import { SITE_BUILDER_DOCS_URL } from '../setupOptions'
import { type PromptCopyState, oauthSetupTabLogic } from './oauthSetupTabLogic'

const PROMPT_COPY_MESSAGES: Record<PromptCopyState, string> = {
    copied: 'Paste it into your coding agent.',
    failed: 'Copying was blocked. Copy the prompt below.',
}

export function SetupTabInstallOptions(): JSX.Element {
    const { hogSetupPrompt, promptCopyState, otherWaysOpen, pullRequestOptionAvailable } = useValues(oauthSetupTabLogic)
    const { copyPrompt, promptCopied, setOtherWaysOpen, openPullRequestFlow, siteBuilderDocsOpened } =
        useActions(oauthSetupTabLogic)

    return (
        <>
            <div className="flex flex-col items-center text-center">
                <LemonButton
                    type="primary"
                    icon={promptCopyState === 'copied' ? <IconCheck /> : <IconCopy />}
                    onClick={() => copyPrompt()}
                    data-attr="oauth-setup-tab-option-hog_setup"
                >
                    {promptCopyState === 'copied' ? 'Copied' : 'Copy setup prompt'}
                </LemonButton>
                {/* Mounted before any copy, so screen readers announce the message when it appears. */}
                <span aria-live="polite" className={cn('text-xs text-secondary', promptCopyState && 'mt-1.5')}>
                    {promptCopyState ? PROMPT_COPY_MESSAGES[promptCopyState] : null}
                </span>
            </div>
            {promptCopyState === 'failed' && (
                <CodeSnippet language={Language.Text} wrap thing="prompt" onCopy={promptCopied} className="w-full">
                    {hogSetupPrompt}
                </CodeSnippet>
            )}
            <div className="flex flex-col items-center gap-2">
                <button
                    type="button"
                    aria-expanded={otherWaysOpen}
                    onClick={() => setOtherWaysOpen(!otherWaysOpen)}
                    className="inline-flex cursor-pointer items-center gap-1 text-xs text-secondary hover:text-primary"
                    data-attr="oauth-setup-tab-other-ways"
                >
                    Other ways to install
                    <IconChevronDown
                        className={cn(
                            'size-3 transition-transform motion-reduce:transition-none',
                            otherWaysOpen && 'rotate-180'
                        )}
                    />
                </button>
                {otherWaysOpen && (
                    <div className="flex flex-wrap items-center justify-center gap-2">
                        {pullRequestOptionAvailable && (
                            <LemonButton
                                type="secondary"
                                size="small"
                                icon={<IconGithub />}
                                onClick={() => openPullRequestFlow()}
                                data-attr="oauth-setup-tab-option-github"
                            >
                                Open a pull request
                            </LemonButton>
                        )}
                        <LemonButton
                            type="secondary"
                            size="small"
                            icon={<IconGlobe />}
                            to={SITE_BUILDER_DOCS_URL}
                            targetBlank
                            // Link skips onClick for a modified click, and a middle click fires only onAuxClick.
                            onClickCapture={() => siteBuilderDocsOpened()}
                            onAuxClick={(event) => event.button === 1 && siteBuilderDocsOpened()}
                            data-attr="oauth-setup-tab-option-no_codebase"
                        >
                            Website builder guides
                        </LemonButton>
                    </div>
                )}
            </div>
        </>
    )
}
