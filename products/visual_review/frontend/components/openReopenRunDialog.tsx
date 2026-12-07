import { LemonDialog } from 'lib/lemon-ui/LemonDialog'

/** Confirms undoing the finalize of a pull request's newest run. */
export function openReopenRunDialog(prNumber: number | null | undefined, onConfirm: () => void): void {
    LemonDialog.open({
        title: 'Reopen this run?',
        description: (
            <p className="m-0">
                This undoes the finalize{prNumber ? ` of PR #${prNumber}` : ''}, so its decisions can change again. The
                status check goes back to waiting until someone finalizes the run again. Accepts and rejects stay as
                they are.
            </p>
        ),
        primaryButton: {
            children: 'Reopen run',
            onClick: onConfirm,
            'data-attr': 'visual-review-reopen-run-confirm',
        },
        secondaryButton: { children: 'Cancel' },
    })
}
