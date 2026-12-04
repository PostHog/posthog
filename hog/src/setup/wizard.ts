import type { Context } from '@/core/context'
import { EXIT_CANCELLED, HogError, wrapFailure } from '@/core/errors'
import { cancelled, type Prompts } from '@/core/prompts'
import { regionOf } from '@/posthog/host'
import { fallbackHost, readSettings } from '@/posthog/settings'

import { blockStage } from './agents-md'
import { readState, setupScope, type SetupScope } from './state'

const WIZARD = '@posthog/wizard@latest'
const OR_ASK_AGENT = 'or ask your coding agent to run `hog setup` in this folder.'

async function wizardApplies(ctx: Context, scope: SetupScope): Promise<boolean> {
    // The Wizard's --no-telemetry stops only its run progress, so an opt-out keeps hog's own steps.
    if (ctx.globals.noTelemetry || ctx.globals.host !== undefined) {
        return false
    }
    if ((await readState(ctx, scope)) || (await blockStage(ctx.runtime, scope.folder))) {
        return false
    }
    const host = (await ctx.config())?.config.host ?? fallbackHost(await readSettings(ctx.runtime))
    return host === undefined || regionOf(host) !== undefined
}

export async function handToWizard(ctx: Context, prompts: Prompts): Promise<boolean> {
    const scope = await setupScope(ctx)
    if (!(await wizardApplies(ctx, scope))) {
        return false
    }

    prompts.note(
        'The setup agent installs PostHog in this app. hog runs it with `npx @posthog/wizard@latest`. The first run downloads it, which can take a minute.',
        'Starting the Wizard'
    )
    ctx.telemetry.describeRun({ setup_action: 'wizard' })
    const { projectId, configProjectId } = await ctx.loginQuery()
    const project = projectId ?? configProjectId
    const argv = ['npx', '-y', WIZARD, ...(project === undefined ? [] : ['--project-id', String(project)])]
    // A variable and not an argument, because Bun refuses an argument with & or % for npx.cmd on Windows.
    const exitCode = await ctx.runtime
        .runCommand(argv, { POSTHOG_WIZARD_INSTALL_DIR: scope.folder })
        .catch((error: unknown) => {
            throw wrapFailure(
                'setup_wizard_not_started',
                "hog couldn't start npx, which runs the Wizard",
                error,
                `Install Node.js 22.22 or later and run \`hog setup\` again, ${OR_ASK_AGENT}`
            )
        })
    if (exitCode === EXIT_CANCELLED) {
        throw cancelled()
    }
    if (exitCode !== 0) {
        throw new HogError(
            'setup_wizard_failed',
            `The Wizard exited with code ${exitCode}.`,
            `Its output above says why. Run \`hog setup\` to try again, ${OR_ASK_AGENT}`
        )
    }
    return true
}
