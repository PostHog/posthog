import type { Context } from '@/core/context'
import { EXIT_CANCELLED, HogError } from '@/core/errors'
import { cancelled, type Prompts } from '@/core/prompts'
import { regionOf } from '@/posthog/host'

import { cloneIsConnected } from './run'
import { completed, SetupRun } from './setup-run'
import { hasRead, readState, setupScope } from './state'
import { RULES_READ, SKILL_READ } from './steps/05-install'

const WIZARD = '@posthog/wizard@latest'

async function wizardApplies(run: SetupRun): Promise<boolean> {
    const { ctx, state } = run
    // Read install files mean that someone is installing the app by hog's steps.
    if (state && [SKILL_READ, RULES_READ].some((file) => hasRead(state, file))) {
        return false
    }
    if (completed(run, 'install') || completed(run, 'connected') || (!state && (await cloneIsConnected(run)))) {
        return false
    }
    // The Wizard is for PostHog Cloud. `run.target()` can't tell, because it drops a self-hosted host in
    // posthog.json.
    const host = ctx.globals.host ?? (await ctx.config())?.config.host ?? state?.host
    return host === undefined || regionOf(host) !== undefined
}

// Runs the Wizard in place of hog's steps, and says whether it did.
export async function handToWizard(ctx: Context, prompts: Prompts): Promise<boolean> {
    const scope = await setupScope(ctx)
    const run = new SetupRun(ctx, { next: false }, scope, await readState(ctx, scope))
    if (!(await wizardApplies(run))) {
        return false
    }

    prompts.note(
        'The setup agent installs PostHog in this app. The first run downloads it, which can take a minute.',
        'Starting the Wizard'
    )
    const telemetry = ctx.globals.noTelemetry ? ['--no-telemetry'] : []
    // runCommand starts in the home folder, so the app's node_modules and .npmrc can't change which
    // package npx runs.
    const exitCode = await ctx.runtime
        .runCommand(['npx', '-y', WIZARD, '--install-dir', scope.folder, ...telemetry])
        .catch(() => {
            throw new HogError(
                'setup_wizard_not_started',
                "hog couldn't start npx, which runs the Wizard.",
                'Install Node.js 22.22 or later and run `hog setup` again, or ask your coding agent to run `hog setup` in this folder.'
            )
        })
    if (exitCode === EXIT_CANCELLED) {
        throw cancelled()
    }
    if (exitCode !== 0) {
        throw new HogError(
            'setup_wizard_failed',
            `The Wizard exited with code ${exitCode}.`,
            'Its output above says why. Run `hog setup` to try again.'
        )
    }
    return true
}
