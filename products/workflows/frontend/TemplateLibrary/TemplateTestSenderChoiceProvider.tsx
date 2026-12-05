import { useValues } from 'kea'
import { ReactNode, useMemo } from 'react'

import {
    SandboxSenderChoice,
    SandboxSenderChoiceContext,
} from 'scenes/hog-functions/email-templater/SandboxSenderChoiceContext'
import type { EmailTemplateFrom } from 'scenes/hog-functions/email-templater/types'

import { sandboxSenderLogic } from '../Channels/sandboxSenderLogic'

export function TemplateTestSenderChoiceProvider({
    onTestSender,
    from,
    onChangeFrom,
    children,
}: {
    onTestSender: boolean
    from: EmailTemplateFrom | undefined
    onChangeFrom: (from: EmailTemplateFrom) => void
    children: ReactNode
}): JSX.Element {
    const { sandboxStatus } = useValues(sandboxSenderLogic)
    const fromLine = sandboxStatus?.from_address
        ? `${sandboxStatus.display_name} <${sandboxStatus.from_address}>`
        : null
    const selected = !from?.integrationId && !from?.integrationIds?.length
    const choice = useMemo<SandboxSenderChoice | null>(
        () =>
            onTestSender
                ? {
                      selected,
                      onlySender: false,
                      fromLine,
                      onSelect: () => onChangeFrom({ ...from, integrationId: undefined, integrationIds: undefined }),
                      nextStepNote: 'Once you verify a sending domain, this email moves to it.',
                  }
                : null,
        [onTestSender, selected, fromLine, from, onChangeFrom]
    )
    return <SandboxSenderChoiceContext.Provider value={choice}>{children}</SandboxSenderChoiceContext.Provider>
}
