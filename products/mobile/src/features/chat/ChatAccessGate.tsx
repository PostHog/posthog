import { type ReactElement, type ReactNode, useEffect, useState } from 'react'
import { Linking } from 'react-native'

import { track } from '@/lib/analytics'
import { AiConsentSheet } from './AiConsentSheet'
import { AiOrgNotice } from './AiOrgNotice'
import { PRIVACY_POLICY_URL } from './aiAccess'
import { type ChatAccessState, chatBlocked } from './useChatAccess'

interface ChatAccessGateProps {
    /** From `useChatAccess`, which the screen calls so the rest of the chat can follow the same check. */
    chatAccess: ChatAccessState
    /** "Not now" on the consent sheet. The chat closes, because it cannot send without consent. */
    onDecline: () => void
    /** The composer and anything else that sends to the agent. */
    children: ReactNode
}

export function ChatAccessGate({ chatAccess, onDecline, children }: ChatAccessGateProps): ReactElement {
    const { access, rechecking, accept, checkAgain } = chatAccess
    const [declined, setDeclined] = useState(false)
    const kind = access.kind

    useEffect(() => {
        if (kind === 'needs_consent') {
            track('mobile_ai_consent_shown')
        } else if (kind === 'org_blocked' || kind === 'org_unknown') {
            track('mobile_ai_org_notice_shown', { reason: kind === 'org_blocked' ? 'not_approved' : 'unknown' })
        }
    }, [kind])

    const accepted = (): void => {
        accept()
        track('mobile_ai_consent_accepted')
    }
    const decline = (): void => {
        if (declined) {
            return
        }
        setDeclined(true)
        track('mobile_ai_consent_declined')
        onDecline()
    }

    if (chatBlocked(access)) {
        const settingsUrl = access.kind === 'org_blocked' ? access.settingsUrl : null
        return (
            <AiOrgNotice
                reason={access.kind === 'org_blocked' ? 'not_approved' : 'unknown'}
                canApprove={access.kind === 'org_blocked' && access.canApprove}
                organizationName={access.kind === 'org_blocked' ? access.organizationName : null}
                onOpenSettings={
                    settingsUrl
                        ? () => {
                              track('mobile_ai_org_settings_opened')
                              Linking.openURL(settingsUrl).catch(() => undefined)
                          }
                        : null
                }
                onCheckAgain={checkAgain}
                checking={rechecking}
            />
        )
    }
    return (
        <>
            {access.kind === 'ready' || access.kind === 'checking' ? children : null}
            {/* The sheet stays mounted after Continue, so it slides out while the composer appears. */}
            <AiConsentSheet
                visible={access.kind === 'needs_consent' && !declined}
                onContinue={accepted}
                onNotNow={decline}
                onOpenPrivacyPolicy={() => {
                    Linking.openURL(PRIVACY_POLICY_URL).catch(() => undefined)
                }}
            />
        </>
    )
}
