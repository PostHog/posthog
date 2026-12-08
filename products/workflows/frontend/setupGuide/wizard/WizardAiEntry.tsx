import { useActions, useValues } from 'kea'

import { IconSparkles } from '@posthog/icons'
import { LemonButton, LemonTextArea } from '@posthog/lemon-ui'

import { AgentPromptButton } from 'lib/components/AgentPromptButton/AgentPromptButton'

import { workflowAgentPrompt } from './workflowAgentPrompt'
import { workflowsOnboardingWizardLogic } from './workflowsOnboardingWizardLogic'

const AI_DESCRIPTION_MAX_LENGTH = 3000

const PLACEHOLDER =
    "For example: when someone signs up, send a welcome email. After 3 days, if they haven't invited a teammate, send a tip about inviting one."

export function WizardAiEntry(): JSX.Element {
    const { aiDescription, inAppAiBuilderAvailable, agentPromptAvailable } = useValues(workflowsOnboardingWizardLogic)
    const { setAiDescription, buildWithPostHogAi, agentPromptOpened } = useActions(workflowsOnboardingWizardLogic)

    return (
        <div
            className="rounded-lg border-2 border-accent bg-surface-primary p-5 flex flex-col gap-3"
            data-attr="workflows-onboarding-wizard-ai-entry"
        >
            <div className="flex items-center gap-2">
                <IconSparkles className="size-5 text-ai" />
                <h3 className="m-0 text-lg font-semibold">Describe it, and AI builds it</h3>
            </div>
            <p className="m-0 text-secondary">
                Say who it's for, what starts it, and what it sends. AI drafts the workflow, and nothing sends until you
                launch it.
            </p>
            <LemonTextArea
                value={aiDescription}
                onChange={setAiDescription}
                placeholder={PLACEHOLDER}
                aria-label="Describe your workflow"
                minRows={3}
                maxLength={AI_DESCRIPTION_MAX_LENGTH}
                data-attr="workflows-onboarding-wizard-ai-description"
            />
            <div className="flex flex-wrap items-center gap-2">
                {inAppAiBuilderAvailable && (
                    <LemonButton
                        type="primary"
                        size="small"
                        icon={<IconSparkles />}
                        onClick={buildWithPostHogAi}
                        data-attr="workflows-onboarding-wizard-build-with-ai"
                    >
                        Build it with PostHog AI
                    </LemonButton>
                )}
                {inAppAiBuilderAvailable && agentPromptAvailable && <span className="text-secondary text-sm">or</span>}
                {agentPromptAvailable && (
                    <>
                        <AgentPromptButton
                            actions={[
                                {
                                    key: 'workflow',
                                    label: 'workflow prompt',
                                    buildPrompt: () => workflowAgentPrompt(aiDescription),
                                },
                            ]}
                            pinnedAgentKey="clipboard"
                            excludeAgentKeys={['posthog-ai', 'claude-code-web', 'cursor']}
                            label="Copy prompt for your agent"
                            appearance="lemon"
                            lemonType={inAppAiBuilderAvailable ? 'secondary' : 'primary'}
                            onRun={({ agentKey }) => agentPromptOpened(agentKey)}
                            data-attr="workflows-onboarding-wizard-agent-prompt"
                        />
                        <span className="text-secondary text-xs">
                            Your agent builds it through the PostHog MCP server.
                        </span>
                    </>
                )}
            </div>
        </div>
    )
}
