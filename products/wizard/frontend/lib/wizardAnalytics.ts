import type { RunEnvironmentEnumApi, WizardRunApi, WizardRunArtifactApi } from '../generated/api.schemas'

export function wizardEventProperties(
    projectId: number | string | null,
    environment: RunEnvironmentEnumApi
): Record<string, string | null> {
    return {
        event_source: 'wizard_ui',
        project_id: projectId === null ? null : String(projectId),
        environment,
        run_surface: environment,
    }
}

export function wizardRunEventProperties(run: WizardRunApi): Record<string, string | null> {
    return {
        ...wizardEventProperties(run.team_id, run.environment),
        wizard_run_id: run.id,
        ...(run.environment === 'cloud' ? { task_run_id: run.id } : {}),
        program_id: run.program.id,
        wizard_version: run.program.wizard_version,
        version: run.program.wizard_version,
        command: run.program.command[0] ?? 'default',
        workspace_type: run.workspace.type,
        status: run.status,
    }
}

// pinned: analytics property values — the `type` values match the backend's artifact created event.
export function wizardArtifactEventProperties(artifact: WizardRunArtifactApi): {
    type: 'diff' | 'pull_request' | 'notebook' | 'spend_projection'
    url: string | null
    name: string
} {
    switch (artifact.artifact_type) {
        case 'pull_request':
            return { type: 'pull_request', url: artifact.url, name: `Pull request #${artifact.number}` }
        case 'git_diff':
            return { type: 'diff', url: null, name: 'Git diff' }
        case 'notebook':
            return { type: 'notebook', url: null, name: 'Notebook' }
        case 'spend_projection':
            return { type: 'spend_projection', url: null, name: 'Spend projection' }
    }
}
