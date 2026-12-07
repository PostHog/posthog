export function workflowAgentPrompt(description: string): string {
    const ask = description.trim()
    return [
        ask
            ? `Build a PostHog workflow that does this: ${ask}`
            : 'Build my first PostHog workflow. First ask me what it should do: who it is for, what starts it, and which messages it sends.',
        '',
        '1. Read which events and person properties this project has, so the trigger and the filters use real names. If more than one event fits, ask me.',
        '2. Create it as a draft with the workflows-create tool, with the content of every message written out. Do not launch it.',
        '3. Send me the link to the draft, and list what I should check before I launch it.',
    ].join('\n')
}
