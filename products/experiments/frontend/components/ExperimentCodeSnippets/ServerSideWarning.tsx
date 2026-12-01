import { LemonBanner, Link } from '@posthog/lemon-ui'

export function ServerSideWarning(): JSX.Element {
    return (
        <LemonBanner type="warning" className="mt-2">
            Server-side experiment metrics require you to manually send the feature flag information.{' '}
            <Link to="https://posthog.com/docs/experiments/adding-experiment-code" target="_blank">
                See this tutorial for more information.
            </Link>
        </LemonBanner>
    )
}
