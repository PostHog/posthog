import { runNext, type Step } from '../setup-run'
import { SETUP_COMMAND } from '../state'

export const connected: Step = {
    summary: () => 'Wrote the final PostHog section to `AGENTS.md`',

    async advance(run) {
        const { ctx, state } = run
        if (!run.input.next) {
            return runNext(
                'setup_connect_pending',
                `Run \`${SETUP_COMMAND}\` to finish setup and list the PostHog commands in \`AGENTS.md\`.`
            )
        }

        await run.writeFinalBlock(state?.products ?? [])

        const startedAt = state?.startedAt ?? ctx.runtime.now()
        await run.complete('connected')
        ctx.telemetry.capture('hog setup completed', {
            products: state?.products ?? [],
            duration_ms: ctx.runtime.now() - startedAt,
        })

        return undefined
    },
}
