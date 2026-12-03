import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { resolve } from 'path'
import { defineConfig } from 'vite'
import dts from 'vite-plugin-dts'

export default defineConfig({
    plugins: [
        react(),
        tailwindcss(),
        dts({
            tsconfigPath: resolve(import.meta.dirname, 'tsconfig.build.json'),
            exclude: ['src/**/*.stories.tsx', 'src/**/*.stories.ts'],
            // An inferred type that names a dependency's private module emits an import path consumers
            // cannot resolve, and their types silently become `any`. Fail the build instead.
            afterBuild: (emittedFiles) => {
                const unresolvable = [...emittedFiles]
                    .filter(([, content]) => content.includes("import('node_modules"))
                    .map(([file]) => file)
                if (unresolvable.length > 0) {
                    throw new Error(
                        `Declarations import from node_modules by path. Annotate the export with a public type:\n${unresolvable.join('\n')}`
                    )
                }
            },
        }),
    ],
    build: {
        lib: {
            entry: resolve(import.meta.dirname, 'src/index.ts'),
            formats: ['es', 'cjs'],
            fileName: (format) => `index.${format === 'es' ? 'js' : 'cjs'}`,
        },
        rolldownOptions: {
            // One ES file per source module. The app's bundler splits code by file, so a single-file build
            // puts every primitive on a page that uses one. frontend/bin/quillImports.mjs relies on
            // this layout: it reads dist/index.js to find the file that defines each export.
            output: [
                { format: 'es', preserveModules: true, preserveModulesRoot: 'src', entryFileNames: '[name].js' },
                { format: 'cjs', entryFileNames: 'index.cjs' },
            ],
            external: [
                'react',
                'react-dom',
                'react/jsx-runtime',
                '@posthog/quill-tokens',
                '@base-ui/react',
                /^@base-ui\/react\//,
                'lucide-react',
                'vaul',
                'react-resizable-panels',
                'class-variance-authority',
                'clsx',
                'tailwind-merge',
                'tw-animate-css',
                '@fontsource-variable/inter',
            ],
        },
        cssCodeSplit: false,
    },
})
