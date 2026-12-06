import { useValues } from 'kea'

import { AdminLoginButtons } from '~/layout/navigation/ImpersonationNotice/AdminLoginButtons'
import { impersonationNoticeLogic } from '~/layout/navigation/ImpersonationNotice/impersonationNoticeLogic'

import { TicketSidebarPanel } from '../../components/TicketSidebarWidgets/TicketSidebarPanel'

export function StaffActionsPanel(): JSX.Element {
    const { ticketContext, adminLoginUrls } = useValues(impersonationNoticeLogic)

    return (
        <TicketSidebarPanel title="Staff actions" defaultOpen>
            <div className="space-y-2">
                <div className="flex flex-col gap-2">
                    <span className="text-xs text-muted-alt break-all">
                        {ticketContext?.email ? (
                            <>
                                Customer:{' '}
                                <span className={ticketContext.isEmailUnverified ? undefined : 'text-success'}>
                                    {ticketContext.email}
                                </span>
                                {ticketContext.isEmailUnverified && ' (not verified)'}
                            </>
                        ) : (
                            'No customer email on this ticket'
                        )}
                    </span>
                    <AdminLoginButtons ticketContext={ticketContext} adminLoginUrls={adminLoginUrls} />
                </div>
            </div>
        </TicketSidebarPanel>
    )
}
