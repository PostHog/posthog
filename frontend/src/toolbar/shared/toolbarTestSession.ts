import { OAUTH_LOCALSTORAGE_KEY } from '~/toolbar/shared/utils'
import { ToolbarProps } from '~/types'

/** A page session only comes from the uiHost-bound OAuth storage, so tests store the session their props name there. */
export function withStoredSession(props: ToolbarProps): ToolbarProps {
    const { accessToken, refreshToken, clientId, ...rest } = props
    localStorage.setItem(
        OAUTH_LOCALSTORAGE_KEY,
        JSON.stringify({
            accessToken,
            refreshToken,
            clientId: clientId ?? 'test-client',
            teamId: props.teamId,
            projectId: props.projectId,
            uiHost: props.uiHost ?? props.apiURL,
        })
    )
    return rest
}
