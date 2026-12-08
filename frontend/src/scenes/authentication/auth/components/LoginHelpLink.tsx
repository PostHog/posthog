import { useActions, useValues } from 'kea'

import { supportLogic } from 'lib/components/Support/supportLogic'
import { Link } from 'lib/lemon-ui/Link'
import { preflightLogic } from 'lib/logic/preflightLogic'

import { authLogic } from '../authLogic'
import { loginLogic } from '../loginLogic'

/** A support entry point for people who cannot get into the app. People who can log in should use the
 * in-app help instead, which attaches their account to the ticket. */
export function LoginHelpLink(): JSX.Element | null {
    const { step, entry } = useValues(authLogic)
    const { login, generalError } = useValues(loginLogic)
    const { preflight } = useValues(preflightLogic)
    const { openSupportForm } = useActions(supportLogic)

    // A new email entered at /login moves on to signup without changing the URL, so `entry` alone
    // would keep the link on the signup card
    const isLoginScreen = step === 'login' || (step === 'email' && entry === 'login')
    // Self-hosted instances get no support, and a login error already carries its own help link
    if (!isLoginScreen || !preflight?.cloud || generalError) {
        return null
    }

    return (
        <p className="mt-6 mb-0 text-sm text-secondary text-center">
            <span>Can't log in?</span>{' '}
            <Link
                data-attr="login-help-contact-support"
                onClick={(e) => {
                    e.preventDefault()
                    openSupportForm({ kind: 'support', email: login.email })
                }}
                className="font-semibold no-underline cursor-pointer hover:underline hover:underline-offset-2 text-warning"
            >
                Contact support
            </Link>
        </p>
    )
}
