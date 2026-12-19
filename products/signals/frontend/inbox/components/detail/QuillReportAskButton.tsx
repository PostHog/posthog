import { useActions, useValues } from 'kea'

import { IconChevronDown, IconSparkles } from '@posthog/icons'
import {
    Button,
    ButtonGroup,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { todayReportLogic } from 'scenes/project-homepage/today/todayReportLogic'

import { reportQuickAskLogic } from '../../logics/reportQuickAskLogic'
import { SignalReport } from '../../types'
import { REPORT_PR_AI_ACTION_ICONS } from './reportPrAiActionIcons'

/** Opens the question box for PostHog AI. It sits beside the primary action, as on the Home report. */
export function QuillReportAskButton({ report }: { report: SignalReport }): JSX.Element {
    const logic = todayReportLogic({ reportId: report.id })
    const { composerOpen, reportUrl } = useValues(logic)
    const { openComposer } = useActions(logic)
    const quickAskLogic = reportQuickAskLogic({ report, reportUrl })
    const { prActions } = useValues(quickAskLogic)
    const { startPrAction } = useActions(quickAskLogic)

    const askButton = (
        <Button onClick={() => openComposer()} aria-expanded={composerOpen} data-attr="inbox-report-ask">
            <IconSparkles />
            Ask about it
        </Button>
    )

    if (prActions.length === 0) {
        return askButton
    }

    return (
        <ButtonGroup>
            {askButton}
            <DropdownMenu>
                <DropdownMenuTrigger
                    render={
                        <Button
                            size="icon"
                            aria-label="More AI actions"
                            tooltip="More AI actions"
                            data-attr="inbox-report-ask-ai-actions"
                        />
                    }
                >
                    <IconChevronDown />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                    {prActions.map((action) => (
                        <DropdownMenuItem
                            key={action.key}
                            description={action.tooltip}
                            disabledReason={action.disabledReason}
                            onClick={() => startPrAction(action)}
                            data-attr={action.dataAttr}
                        >
                            {REPORT_PR_AI_ACTION_ICONS[action.key]}
                            {action.label}
                        </DropdownMenuItem>
                    ))}
                </DropdownMenuContent>
            </DropdownMenu>
        </ButtonGroup>
    )
}
