// Bun 1.4.2 output of a two-file app: `esm` is `bun build src/index.ts --target=bun --minify
// --sourcemap=linked`, `cjs` adds `--format=cjs`, `hashbang` builds an entry that starts with `#!`,
// `external` uses `--sourcemap=external`, and `compiled` adds `--compile --outfile app`. Strings keep
// a formatter from changing the exact bytes that a debug ID and a map describe.

export const BUN_EXECUTABLE = new Uint8Array([0xcf, 0xfa, 0xed, 0xfe, 0x0c, 0x00, 0x00, 0x01])
export const BUN_COMPILED_DEBUG_ID = '0DEC47A8FA89B47E64756E2164756E21'

export const BUN_BUILD: Record<string, string> = {
    'esm/index.js':
        '// @bun\nfunction t(r){if(r.length===0)throw Error("The cart is empty");return r.length}try{t([])}catch(r){console.log(r.stack)}\n\n//# debugId=887157DBF7A9F52264756E2164756E21\n//# sourceMappingURL=index.js.map\n',
    'esm/index.js.map':
        '{\n  "version": 3,\n  "sources": ["../../src/lib/helper.ts", "../../src/index.ts"],\n  "sourcesContent": [\n    "export function checkout(cart: string[]): number {\\n    if (cart.length === 0) {\\n        throw new Error(\'The cart is empty\')\\n    }\\n    return cart.length\\n}\\n",\n    "import { checkout } from \'./lib/helper\'\\n\\ntry {\\n    checkout([])\\n} catch (error) {\\n    console.log((error as Error).stack)\\n}\\n"\n  ],\n  "mappings": ";AAAO,SAAS,CAAQ,CAAC,EAAwB,CAC7C,GAAI,EAAK,SAAW,EAChB,MAAU,MAAM,mBAAmB,EAEvC,OAAO,EAAK,OCFhB,GAAI,CACA,EAAS,CAAC,CAAC,EACb,MAAO,EAAO,CACZ,QAAQ,IAAK,EAAgB,KAAK",\n  "debugId": "887157DBF7A9F52264756E2164756E21",\n  "names": []\n}',
    'cjs/index.js':
        '// @bun @bun-cjs\n(function(exports, require, module, __filename, __dirname) {function t(r){if(r.length===0)throw Error("The cart is empty");return r.length}try{t([])}catch(r){console.log(r.stack)}})\n\n//# debugId=34D919D3879E4FED64756E2164756E21\n//# sourceMappingURL=index.js.map\n',
    'cjs/index.js.map':
        '{\n  "version": 3,\n  "sources": ["../../src/lib/helper.ts", "../../src/index.ts"],\n  "sourcesContent": [\n    "export function checkout(cart: string[]): number {\\n    if (cart.length === 0) {\\n        throw new Error(\'The cart is empty\')\\n    }\\n    return cart.length\\n}\\n",\n    "import { checkout } from \'./lib/helper\'\\n\\ntry {\\n    checkout([])\\n} catch (error) {\\n    console.log((error as Error).stack)\\n}\\n"\n  ],\n  "mappings": ";4DAAO,SAAS,CAAQ,CAAC,EAAwB,CAC7C,GAAI,EAAK,SAAW,EAChB,MAAU,MAAM,mBAAmB,EAEvC,OAAO,EAAK,OCFhB,GAAI,CACA,EAAS,CAAC,CAAC,EACb,MAAO,EAAO,CACZ,QAAQ,IAAK,EAAgB,KAAK",\n  "debugId": "34D919D3879E4FED64756E2164756E21",\n  "names": []\n}',
    'hashbang/cli.js':
        '#!/usr/bin/env bun\n// @bun @bun-cjs\n(function(exports, require, module, __filename, __dirname) {function t(r){if(r.length===0)throw Error("The cart is empty");return r.length}try{t([])}catch(r){console.log(r.stack)}})\n\n//# debugId=CBB774DDA0FD0E0064756E2164756E21\n//# sourceMappingURL=cli.js.map\n',
    'hashbang/cli.js.map':
        '{\n  "version": 3,\n  "sources": ["../../src/lib/helper.ts", "../../src/cli.ts"],\n  "sourcesContent": [\n    "export function checkout(cart: string[]): number {\\n    if (cart.length === 0) {\\n        throw new Error(\'The cart is empty\')\\n    }\\n    return cart.length\\n}\\n",\n    "#!/usr/bin/env bun\\nimport { checkout } from \\"./lib/helper\\"\\n\\ntry {\\n    checkout([])\\n} catch (error) {\\n    console.log((error as Error).stack)\\n}\\n"\n  ],\n  "mappings": ";;4DAAO,SAAS,CAAQ,CAAC,EAAwB,CAC7C,GAAI,EAAK,SAAW,EAChB,MAAU,MAAM,mBAAmB,EAEvC,OAAO,EAAK,OCDhB,GAAI,CACA,EAAS,CAAC,CAAC,EACb,MAAO,EAAO,CACZ,QAAQ,IAAK,EAAgB,KAAK",\n  "debugId": "CBB774DDA0FD0E0064756E2164756E21",\n  "names": []\n}',
    'external/index.js':
        '// @bun\n// src/lib/helper.ts\nfunction checkout(cart) {\n  if (cart.length === 0) {\n    throw new Error("The cart is empty");\n  }\n  return cart.length;\n}\n\n// src/index.ts\ntry {\n  checkout([]);\n} catch (error) {\n  console.log(error.stack);\n}\n\n//# debugId=2DA13D33191C610164756E2164756E21\n',
    'external/index.js.map':
        '{\n  "version": 3,\n  "sources": ["../../src/lib/helper.ts", "../../src/index.ts"],\n  "sourcesContent": [\n    "export function checkout(cart: string[]): number {\\n    if (cart.length === 0) {\\n        throw new Error(\'The cart is empty\')\\n    }\\n    return cart.length\\n}\\n",\n    "import { checkout } from \'./lib/helper\'\\n\\ntry {\\n    checkout([])\\n} catch (error) {\\n    console.log((error as Error).stack)\\n}\\n"\n  ],\n  "mappings": ";;AAAO,SAAS,QAAQ,CAAC,MAAwB;AAAA,EAC7C,IAAI,KAAK,WAAW,GAAG;AAAA,IACnB,MAAM,IAAI,MAAM,mBAAmB;AAAA,EACvC;AAAA,EACA,OAAO,KAAK;AAAA;;;ACFhB,IAAI;AAAA,EACA,SAAS,CAAC,CAAC;AAAA,EACb,OAAO,OAAO;AAAA,EACZ,QAAQ,IAAK,MAAgB,KAAK;AAAA;",\n  "debugId": "2DA13D33191C610164756E2164756E21",\n  "names": []\n}',
    'compiled/app.map':
        '{\n  "version": 3,\n  "sources": ["src/lib/helper.ts", "src/index.ts"],\n  "sourcesContent": [\n    "export function checkout(cart: string[]): number {\\n    if (cart.length === 0) {\\n        throw new Error(\'The cart is empty\')\\n    }\\n    return cart.length\\n}\\n",\n    "import { checkout } from \'./lib/helper\'\\n\\ntry {\\n    checkout([])\\n} catch (error) {\\n    console.log((error as Error).stack)\\n}\\n"\n  ],\n  "mappings": ";AAAO,SAAS,CAAQ,CAAC,EAAwB,CAC7C,GAAI,EAAK,SAAW,EAChB,MAAU,MAAM,mBAAmB,EAEvC,OAAO,EAAK,OCFhB,GAAI,CACA,EAAS,CAAC,CAAC,EACb,MAAO,EAAO,CACZ,QAAQ,IAAK,EAAgB,KAAK",\n  "debugId": "0DEC47A8FA89B47E64756E2164756E21",\n  "names": []\n}',
}
