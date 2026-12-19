let heldPrompt = ''

export function holdAiPrompt(prompt: string): void {
    heldPrompt = prompt
}

export function takeHeldAiPrompt(): string {
    const prompt = heldPrompt
    heldPrompt = ''
    return prompt
}
