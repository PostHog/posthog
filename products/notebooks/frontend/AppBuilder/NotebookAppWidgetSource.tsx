import { useActions, useValues } from 'kea'

import { LemonBanner, LemonButton, LemonModal, Spinner } from '@posthog/lemon-ui'

import { CodeEditorResizeable } from 'lib/monaco/CodeEditorResizable'

import { notebookAppWidgetLogic, type NotebookAppWidgetLogicProps } from './notebookAppWidgetLogic'

export function NotebookAppWidgetSource(props: NotebookAppWidgetLogicProps): JSX.Element {
    const { source, sourceLoading, sourceError, sourceOpen } = useValues(notebookAppWidgetLogic(props))
    const { setSourceOpen, loadSource } = useActions(notebookAppWidgetLogic(props))
    return (
        <LemonModal
            isOpen={sourceOpen}
            onClose={() => setSourceOpen(false)}
            title="App source"
            width="70vw"
            footer={<LemonButton onClick={() => setSourceOpen(false)}>Close</LemonButton>}
        >
            {sourceLoading ? (
                <Spinner />
            ) : sourceError ? (
                <LemonBanner type="error" action={{ children: 'Retry', onClick: loadSource }}>
                    {sourceError}
                </LemonBanner>
            ) : source !== null ? (
                <CodeEditorResizeable
                    className="ph-no-capture"
                    language="typescript"
                    value={source}
                    minHeight="20rem"
                    maxHeight="50vh"
                    allowManualResize={false}
                    options={{ readOnly: true, minimap: { enabled: false } }}
                />
            ) : null}
        </LemonModal>
    )
}
