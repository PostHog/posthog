import { BindLogic } from 'kea'

import { WorkflowLogicProps } from '../../../workflowLogic'
import { CanvasCommandButtons } from './CanvasCommandButtons'
import { tileCanvasLogic } from './tileCanvasLogic'

export function CanvasCommandGroup(props: WorkflowLogicProps): JSX.Element {
    return (
        <BindLogic logic={tileCanvasLogic} props={props}>
            <CanvasCommandButtons />
        </BindLogic>
    )
}
