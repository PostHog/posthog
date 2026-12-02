import type { WizardRunApi, WizardRunProjectOptionApi, WizardRunProjectSelectionApi } from '../generated/api.schemas'

export function wizardProjectPathLabel(path: string): string {
    return path === '.' ? './' : `./${path}`
}

// The wizard's own rule for a row a person can pick: the program runs there, or a run can still end there.
export function wizardProjectCanBePicked(project: WizardRunProjectOptionApi): boolean {
    return project.eligible || project.pickable || project.is_run_project
}

// What the wizard's picker shows beside a path.
export function wizardProjectHints(project: WizardRunProjectOptionApi): string {
    return [
        // The root's reason already names it when it is listed as a workspace root.
        project.path === '.' && project.exclusion_reason !== 'workspace-root' ? 'Repository root' : null,
        project.framework_name,
        project.is_main_app ? 'Main app' : null,
        project.exclusion_label,
        project.is_run_project ? 'Where the run started' : null,
    ]
        .filter(Boolean)
        .join(' · ')
}

// A run waits for a pick while its selection has an expiry. A finished run takes no pick.
export function wizardRunPendingProjectSelection(run: WizardRunApi): WizardRunProjectSelectionApi | null {
    const active = run.status === 'created' || run.status === 'running'
    return active && run.project_selection?.expires_at ? run.project_selection : null
}

// The wizard's row order: the folder the run started in, the default, the other eligible projects, then the rest.
export function wizardPickableProjects(selection: WizardRunProjectSelectionApi): WizardRunProjectOptionApi[] {
    const rank = (project: WizardRunProjectOptionApi): number => {
        if (project.is_run_project) {
            return 0
        }
        if (!project.eligible) {
            return 3
        }
        return project.path === selection.default_project ? 1 : 2
    }
    return selection.projects.filter(wizardProjectCanBePicked).sort((a, b) => rank(a) - rank(b))
}

// A main app the program cannot run in stays in view, greyed, so a person sees why it is not the default.
export function wizardUnpickableMainApp(selection: WizardRunProjectSelectionApi): WizardRunProjectOptionApi | null {
    return selection.projects.find((project) => project.is_main_app && !wizardProjectCanBePicked(project)) ?? null
}

export function wizardExcludedProjects(selection: WizardRunProjectSelectionApi): WizardRunProjectOptionApi[] {
    return selection.projects.filter((project) => !wizardProjectCanBePicked(project) && !project.is_main_app)
}

// The picker opens on the default when the program runs there, as the wizard's own picker does.
export function wizardProjectSelectionInitialChoice(selection: WizardRunProjectSelectionApi): string | null {
    const eligible = selection.projects.filter((project) => project.eligible)
    return (
        (eligible.find((project) => project.path === selection.default_project) ?? eligible[0])?.path ??
        wizardPickableProjects(selection)[0]?.path ??
        null
    )
}

export function wizardRunProjectPath(run: WizardRunApi): string | null {
    return run.project_selection?.selected_project ?? null
}

// A completed run whose selection ended with no project had nothing to set up. The words are the wizard's.
export function wizardRunNothingToSetUp(run: Pick<WizardRunApi, 'status' | 'project_selection'>): string | null {
    const selection = run.project_selection
    if (run.status !== 'completed' || !selection || selection.selected_project !== null) {
        return null
    }
    return (
        selection.nothing_to_set_up_message ??
        'The setup agent found nothing in this repository that this program can set up.'
    )
}
