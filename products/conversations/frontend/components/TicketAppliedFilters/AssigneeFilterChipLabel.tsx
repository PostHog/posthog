import { AssigneeLabelDisplay, AssigneeResolver } from '../Assignee/AssigneeDisplay'
import { type AssigneeFilterEntry, toTicketAssignee } from '../Assignee/types'

export function AssigneeFilterChipLabel({ entry }: { entry: AssigneeFilterEntry }): JSX.Element {
    if (entry === 'me') {
        return <>Assignee: Me</>
    }
    if (entry === 'unassigned') {
        return <>Assignee: Unassigned</>
    }
    return (
        <AssigneeResolver assignee={toTicketAssignee(entry)}>
            {({ assignee }) => (
                <>
                    Assignee: <AssigneeLabelDisplay assignee={assignee} size="small" placeholder="Unknown" />
                </>
            )}
        </AssigneeResolver>
    )
}
