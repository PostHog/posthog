import { useValues } from 'kea'

import { openAiPrompt } from 'lib/utils/openAiPrompt'

import { dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { QueryScanBanner } from '~/queries/nodes/DataNode/QueryScanBanner'

export function EditorQueryScanBanner(): JSX.Element | null {
    const { queryScan } = useValues(dataNodeLogic)

    // The editor registers the `execute_sql` tool with the current query, so the assistant reads the
    // query from there and writes its proposal back through the same tool.
    const askAssistant = (): void => {
        if (!queryScan?.assistantPrompt) {
            return
        }
        void openAiPrompt(queryScan.assistantPrompt)
    }

    return <QueryScanBanner className="m-2" queryScan={queryScan} onFixWithAI={askAssistant} />
}
