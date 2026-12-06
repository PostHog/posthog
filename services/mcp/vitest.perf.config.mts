import tsconfigPaths from 'vite-tsconfig-paths'
import { defineConfig } from 'vitest/config'

import { productToolsPaths } from './tests/vitest-product-tools-paths'
import { textLoader } from './tests/vitest-text-loader'

export default defineConfig({
    plugins: [tsconfigPaths({ root: '.' }), productToolsPaths, textLoader],
    test: {
        globals: true,
        environment: 'node',
        testTimeout: 120000,
        setupFiles: ['tests/hono/setup.ts'],
        include: ['tests/hono/**/*.perf.ts'],
    },
})
