import type { WizardRunApi, WizardRunAppOptionApi, WizardRunAppSelectionApi } from '../generated/api.schemas'

export function wizardAppPathLabel(path: string): string {
    return path === '.' ? './' : `./${path}`
}

// The wizard's own rule for a row a person can pick: the program runs there, or a run can still end there.
export function wizardAppCanBePicked(app: WizardRunAppOptionApi): boolean {
    return app.eligible || app.pickable || app.is_run_app
}

// What the wizard's picker shows beside a path.
export function wizardAppHints(app: WizardRunAppOptionApi): string {
    return [
        // The root's reason already names it when it is listed as a workspace root.
        app.path === '.' && app.exclusion_reason !== 'workspace-root' ? 'Repository root' : null,
        app.framework_name,
        app.is_main_app ? 'Main app' : null,
        app.exclusion_label,
        app.is_run_app ? 'Where the run started' : null,
    ]
        .filter(Boolean)
        .join(' · ')
}

// A run waits for a pick while its selection has an expiry. A finished run takes no pick.
export function wizardRunPendingAppSelection(run: WizardRunApi): WizardRunAppSelectionApi | null {
    const active = run.status === 'created' || run.status === 'running'
    return active && run.app_selection?.expires_at ? run.app_selection : null
}

// The wizard's row order: the folder the run started in, the default, the other eligible apps, then the rest.
export function wizardPickableApps(selection: WizardRunAppSelectionApi): WizardRunAppOptionApi[] {
    const rank = (app: WizardRunAppOptionApi): number => {
        if (app.is_run_app) {
            return 0
        }
        if (!app.eligible) {
            return 3
        }
        return app.path === selection.default_app ? 1 : 2
    }
    return selection.apps.filter(wizardAppCanBePicked).sort((a, b) => rank(a) - rank(b))
}

// A main app the program cannot run in stays in view, greyed, so a person sees why it is not the default.
export function wizardUnpickableMainApp(selection: WizardRunAppSelectionApi): WizardRunAppOptionApi | null {
    return selection.apps.find((app) => app.is_main_app && !wizardAppCanBePicked(app)) ?? null
}

export function wizardExcludedApps(selection: WizardRunAppSelectionApi): WizardRunAppOptionApi[] {
    return selection.apps.filter((app) => !wizardAppCanBePicked(app) && !app.is_main_app)
}

// The picker opens on the default when the program runs there, as the wizard's own picker does.
export function wizardAppSelectionInitialChoice(selection: WizardRunAppSelectionApi): string | null {
    const eligible = selection.apps.filter((app) => app.eligible)
    return (
        (eligible.find((app) => app.path === selection.default_app) ?? eligible[0])?.path ??
        wizardPickableApps(selection)[0]?.path ??
        null
    )
}

export function wizardRunAppPath(run: WizardRunApi): string | null {
    return run.app_selection?.selected_app ?? null
}

// A completed run whose selection ended with no app had nothing to set up. The words are the wizard's.
export function wizardRunNothingToSetUp(run: Pick<WizardRunApi, 'status' | 'app_selection'>): string | null {
    const selection = run.app_selection
    if (run.status !== 'completed' || !selection || selection.selected_app !== null) {
        return null
    }
    return (
        selection.nothing_to_set_up_message ??
        'The setup agent found nothing in this repository that this program can set up.'
    )
}
