import { useValues } from 'kea'

import { openAiPrompt } from 'lib/utils/openAiPrompt'

import { DataNodeLogicProps, dataNodeLogic } from '~/queries/nodes/DataNode/dataNodeLogic'
import { QueryScanBanner } from '~/queries/nodes/DataNode/QueryScanBanner'
import { insightVizDataNodeKey } from '~/queries/nodes/InsightViz/insightVizKeys'
import { InsightLogicProps } from '~/types'

export function InsightQueryScanBanner({ insightProps }: { insightProps: InsightLogicProps }): JSX.Element {
    const { queryScan } = useValues(dataNodeLogic({ key: insightVizDataNodeKey(insightProps) } as DataNodeLogicProps))

    const askAssistant = (): void => {
        if (!queryScan?.assistantPrompt) {
            return
        }
        void openAiPrompt(queryScan.assistantPrompt)
    }

    return <QueryScanBanner queryScan={queryScan} onFixWithAI={askAssistant} />
}
