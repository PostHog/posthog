import { IconColumns, IconGraph, IconPlay } from '@posthog/icons'
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle, Kbd, KbdGroup } from '@posthog/quill'

import { IconTableChart } from 'lib/lemon-ui/icons'

/** 'both' is split view before the first run, where one state stands in for both panes. */
type OutputEmptyKind = 'results' | 'chart' | 'both'

const TITLES: Record<OutputEmptyKind, string> = {
    results: 'Run a query to see results',
    chart: 'Run a query to chart it',
    both: 'Run a query to see results and a chart',
}

/**
 * What the results pane shows before the first run. It points at the shortcut and nothing else: the
 * setup agent's card that the Lemon pane shows here was closed by about one in five editor users a
 * month, so the quill editor offers connecting sources from the schema panel instead.
 */
export function QuillOutputEmptyState({
    kind,
    singleStatement,
}: {
    kind: OutputEmptyKind
    singleStatement: boolean
}): JSX.Element {
    return (
        // A short results panel scrolls the state rather than spilling it over the footer. Safe centering
        // keeps its top reachable when it overflows.
        <Empty
            className="min-h-0 flex-1 justify-center-safe! overflow-y-auto border-0"
            data-attr="sql-editor-output-pane-empty-state"
        >
            <EmptyHeader>
                <EmptyMedia variant="icon">
                    {kind === 'chart' ? (
                        <IconGraph />
                    ) : kind === 'both' ? (
                        <IconColumns />
                    ) : singleStatement ? (
                        <IconPlay />
                    ) : (
                        <IconTableChart />
                    )}
                </EmptyMedia>
                <EmptyTitle>{TITLES[kind]}</EmptyTitle>
                <EmptyDescription>
                    Press{' '}
                    <KbdGroup>
                        <Kbd>⌘</Kbd>
                        <Kbd>↵</Kbd>
                    </KbdGroup>{' '}
                    {singleStatement ? (
                        'to run the query.'
                    ) : (
                        <>
                            to run the statement at your cursor. Separate statements with <code>;</code> to run them one
                            at a time.
                        </>
                    )}
                </EmptyDescription>
            </EmptyHeader>
        </Empty>
    )
}
