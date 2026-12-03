import { defineConfig } from 'vitest/config'

export default defineConfig({
    resolve: { tsconfigPaths: true },
    test: {
        globals: true,
        environment: 'node',
        testTimeout: 30000,
        include: ['tests/**/*.test.ts'],
        exclude: ['node_modules/**', 'dist/**'],
    },
})
