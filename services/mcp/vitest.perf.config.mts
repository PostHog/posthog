import { defineConfig } from 'vitest/config'

import { textLoader } from './tests/vitest-text-loader'

export default defineConfig({
    resolve: { tsconfigPaths: true },
    plugins: [textLoader],
    test: {
        globals: true,
        environment: 'node',
        testTimeout: 120000,
        setupFiles: ['tests/hono/setup.ts'],
        include: ['tests/hono/**/*.perf.ts'],
    },
})
