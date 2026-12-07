# Bun output

`cjs/` is the output of `bun build src/index.ts --target=bun --format=cjs --minify --sourcemap=external` from Bun 1.4.2.
Its first line, `// @bun @bun-cjs`, makes Bun run the file as an already wrapped CommonJS function, so a snippet above that line stops the bundle from running.

Do not edit it by hand: the goldens in `golden/e2e/` were recorded from these exact bytes.
