// The tool catalog bundle `pnpm --filter @posthog/mcp build:cli:library` writes. Its contract lives
// in a file with no imports, so hog type-checks without compiling the MCP sources.
declare module '@posthog/mcp/dist/cli-library.mjs' {
    export function createApiToolLibrary(
        options?: import('@posthog/mcp/src/cli/library-types').ApiToolLibraryOptions
    ): Promise<import('@posthog/mcp/src/cli/library-types').ApiToolLibrary>
}

declare module '@posthog/mcp/dist/cli-skills.mjs' {
    export function createSkillsLibrary(
        options: import('@posthog/mcp/src/cli/library-types').SkillsLibraryOptions
    ): import('@posthog/mcp/src/cli/library-types').SkillsLibrary
}
