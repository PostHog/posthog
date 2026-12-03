import { NodeDetailOverview } from './NodeDetailOverview'
import type { ModelMetadataFacts } from './nodeDetailSceneLogic'
import { QuillModelMetadata } from './QuillModelMetadata'

export function QuillNodeDetailOverview({
    id,
    metadata,
}: {
    id: string
    metadata: ModelMetadataFacts | null
}): JSX.Element {
    return <NodeDetailOverview id={id} metadata={metadata && <QuillModelMetadata {...metadata} />} />
}
