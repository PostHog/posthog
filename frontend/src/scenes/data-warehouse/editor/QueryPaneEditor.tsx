import { useValues } from 'kea'
import { useMemo } from 'react'

import { AutoSizer } from 'lib/components/AutoSizer'
import { CodeEditor, CodeEditorProps } from 'lib/monaco/CodeEditor'

import { HogQLQuery } from '~/queries/schema/schema-general'

import { sqlEditorLogic } from './sqlEditorLogic'

export interface QueryPaneEditorProps {
    queryInput: string
    promptError: string | null
    codeEditorProps: Partial<CodeEditorProps>
    sourceQuery: HogQLQuery
    originalValue?: string
    onRun?: () => void
    editorVimModeEnabled?: boolean
    editorVimrc?: string
}

export function useQueryPaneLoading(queryInput: string): boolean {
    const { insightLoading } = useValues(sqlEditorLogic)
    return insightLoading && !queryInput
}

export function QueryPaneEditor({
    theme,
    ...props
}: QueryPaneEditorProps & { theme: 'default' | 'quill' }): JSX.Element {
    const { suggestionPayload, viewUpdateInProgress } = useValues(sqlEditorLogic)
    const queryLoading = useQueryPaneLoading(props.queryInput)
    const readOnly = queryLoading || viewUpdateInProgress || !!suggestionPayload?.readOnly
    const editorOptions = useMemo<CodeEditorProps['options']>(
        () => ({
            minimap: {
                enabled: false,
            },
            wordWrap: 'on',
            scrollBeyondLastLine: props.originalValue !== undefined,
            automaticLayout: true,
            fixedOverflowWidgets: true,
            glyphMargin: true,
            suggest: {
                showInlineDetails: true,
            },
            quickSuggestionsDelay: 300,
            readOnly,
            placeholder: 'Write a SQL query.',
        }),
        [props.originalValue, readOnly]
    )

    return (
        <AutoSizer
            renderProp={({ height, width }) =>
                height && width ? (
                    <CodeEditor
                        language="hogQL"
                        value={props.queryInput}
                        sourceQuery={props.sourceQuery}
                        height={height}
                        width={width}
                        originalValue={props.originalValue}
                        enableVimMode={props.editorVimModeEnabled}
                        vimrc={props.editorVimrc}
                        theme={theme}
                        {...props.codeEditorProps}
                        autoFocus={!queryLoading && (props.codeEditorProps.autoFocus ?? true)}
                        options={editorOptions}
                    />
                ) : null
            }
        />
    )
}
