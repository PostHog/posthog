import { urls } from 'scenes/urls'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { New01SetupAction } from './New01SetupAction'

export function New01ReleaseChapter(): JSX.Element {
    return (
        <div>
            <New01SetupAction
                title="Feature flags"
                description="Roll out a change to a small group first, then expand or turn it off without redeploying. Set defaults for how flags persist across sign-in."
                label="Configure feature flags"
                to={urls.settings('environment-feature-flags')}
                dataAttr="new-01-configure-feature-flags"
                resourceType={AccessControlResourceType.Project}
                accessLevel={AccessControlLevel.Admin}
            />
            <New01SetupAction
                title="Experiments"
                description="Compare versions of a change and see which one improves a metric you care about. Set the default statistical method and confidence level for future experiments."
                label="Configure experiments"
                to={urls.settings('environment-experiments')}
                dataAttr="new-01-configure-experiments"
                resourceType={AccessControlResourceType.Project}
                accessLevel={AccessControlLevel.Admin}
            />
        </div>
    )
}
