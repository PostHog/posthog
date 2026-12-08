import { objectsEqual } from 'lib/utils/objects'

import type { Dashboard } from '../document/dashboardTypes'

/** Undo and redo for a dashboard. A host keeps one of these, so every host gets the same undo behavior. */
export type DashboardHistory = {
    past: Dashboard[]
    present: Dashboard
    future: Dashboard[]
    /** The last edit's run, such as typing in one tile, which a quick next edit in the same run joins. */
    run?: EditRun
}

export type EditRun = { key: string; at: number }

const HISTORY_LIMIT = 100

// Longer than the pause a typed field waits before it saves, so typing with short breaks stays one undo step.
const RUN_GAP_MS = 2000

export function startHistory(dashboard: Dashboard): DashboardHistory {
    return { past: [], present: dashboard, future: [] }
}

/**
 * Adds an edited dashboard as a new undo step, or folds it into the last step when it continues that step's run.
 * An edit that changed nothing adds no step and keeps what could be redone.
 */
export function recordEdit(history: DashboardHistory, next: Dashboard, run?: EditRun): DashboardHistory {
    if (next === history.present || objectsEqual(next, history.present)) {
        return history
    }
    const continues = !!run && history.run?.key === run.key && run.at - history.run.at < RUN_GAP_MS
    const past = continues ? history.past : [...history.past, history.present].slice(-HISTORY_LIMIT)
    return { past, present: next, future: [], run }
}

export function undoEdit(history: DashboardHistory): DashboardHistory {
    if (history.past.length === 0) {
        return history
    }
    return {
        past: history.past.slice(0, -1),
        present: history.past[history.past.length - 1],
        future: [history.present, ...history.future],
    }
}

export function redoEdit(history: DashboardHistory): DashboardHistory {
    if (history.future.length === 0) {
        return history
    }
    return {
        past: [...history.past, history.present],
        present: history.future[0],
        future: history.future.slice(1),
    }
}
