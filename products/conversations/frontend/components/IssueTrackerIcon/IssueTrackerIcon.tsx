import { ICONS } from 'lib/integrations/utils'

import type { IssueTrackerKind } from '../TicketLinkedIssuesPanel/issueTrackers'

export function IssueTrackerIcon({ kind }: { kind: IssueTrackerKind }): JSX.Element {
    return <img src={ICONS[kind]} alt="" className="w-4 h-4 rounded-sm shrink-0" />
}
