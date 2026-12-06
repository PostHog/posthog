import { useValues } from 'kea'

import { SDK_DEFAULTS_DATE } from '@posthog/shared-onboarding/product-analytics'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { apiHostOrigin } from 'lib/utils/apiHost'
import { teamLogic } from 'scenes/teamLogic'

import { JSInstallSnippet } from './js-web'

function EnvVarsSnippet(): JSX.Element {
    const { currentTeam } = useValues(teamLogic)

    return (
        <CodeSnippet language={Language.Bash}>
            {[`POSTHOG_PROJECT_TOKEN=${currentTeam?.api_token}`, `POSTHOG_HOST=${apiHostOrigin()}`].join('\n')}
        </CodeSnippet>
    )
}

function AngularInitializeCodeSnippet(): JSX.Element {
    const { featureFlags } = useValues(featureFlagLogic)
    const isPersonProfilesDisabled = featureFlags[FEATURE_FLAGS.PERSONLESS_EVENTS_NOT_SUPPORTED]
    return (
        <CodeSnippet language={Language.JavaScript}>
            {`// in src/main.ts

import { bootstrapApplication } from '@angular/platform-browser';
import { appConfig } from './app/app.config';
import { AppComponent } from './app/app.component';
import posthog from 'posthog-js'

posthog.init(
  process.env.POSTHOG_PROJECT_TOKEN,
  {
    api_host:process.env.POSTHOG_HOST,
    ${
        !isPersonProfilesDisabled
            ? `person_profiles: 'identified_only', // or 'always' to create profiles for anonymous users as well`
            : null
    }
    defaults: '${SDK_DEFAULTS_DATE}'
  }
)

bootstrapApplication(AppComponent, appConfig)
  .catch((err) => console.error(err));`}
        </CodeSnippet>
    )
}

export function SDKInstallAngularInstructions(): JSX.Element {
    return (
        <>
            <h3>Install posthog-js using your package manager</h3>
            <JSInstallSnippet />
            <h3>Add environment variables</h3>
            <p>
                Add your environment variables to your .env.local file and to your hosting provider (e.g. Vercel,
                Netlify, AWS). You can find your project token in your project settings.
            </p>
            <EnvVarsSnippet />

            <h3>Initialize</h3>
            <p>
                In your <code>src/main.ts</code>, initialize PostHog using your project token and instance address:
            </p>
            <AngularInitializeCodeSnippet />
        </>
    )
}
