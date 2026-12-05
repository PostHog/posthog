import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { createWriteStream, mkdtemp, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, sep } from 'node:path'
import http from 'node:http'
import test from 'node:test'

import {
    downloadWithRetry,
    isTransientDownloadError,
    patchBinaryInstaller,
    patchCliNpmInstaller,
} from './patch-cli-npm-installer.mjs'

const GENERATED_INSTALLER = `const http = require("node:http");

class Package {
  install(suppressLogs = false) {
    return download(this.url)
      .then((res) => {
        return new Promise((resolve, reject) => {
          mkdtemp(\`\${tmpDir}\${sep}\`, (err, directory) => {
            if (err) return reject(err);
            let tempFile = join(directory, this.filename);
            const sink = res.pipe(createWriteStream(tempFile));
            sink.on("error", (err) => reject(err));
            sink.on("close", () => resolve());
          });
        });
      })
      .then(() => {
        const tempFile = this.tempFile;
        const result = spawnSync("powershell.exe", [
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    \`& {
                        param([string]$LiteralPath, [string]$DestinationPath)
                        Expand-Archive -LiteralPath $LiteralPath -DestinationPath $DestinationPath -Force
                    }\`,
                    tempFile,
                    this.installDirectory,
                  ]);
      })
      .then(() => {
        if (!suppressLogs) {
          console.error(\`\${this.name} has been installed!\`);
        }
      });
  }
}
`

// Serves the handler on a local port, and returns a download() like cargo-dist's that resolves with the response.
async function withServer(handler, run) {
    const server = http.createServer(handler)
    await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
    const url = `http://127.0.0.1:${server.address().port}/cli.zip`
    try {
        await run(() => new Promise((resolve, reject) => http.get(url, resolve).on('error', reject)))
    } finally {
        server.closeAllConnections()
        await new Promise((resolve) => server.close(resolve))
    }
}

function serveWholeBody(_req, res) {
    res.end('whole body')
}

function loadPatchedPackage({ binaryExists, download }) {
    const calls = []
    const Package = new Function(
        'require',
        'download',
        'spawnSync',
        'mkdtemp',
        'createWriteStream',
        'tmpDir',
        'sep',
        'join',
        `${patchBinaryInstaller(GENERATED_INSTALLER)}\nreturn Package`
    )(
        () => ({}),
        download,
        (command, args, options) => calls.push({ command, args, options }),
        mkdtemp,
        createWriteStream,
        tmpdir(),
        sep,
        join
    )
    const pkg = Object.assign(new Package(), {
        name: 'posthog-cli',
        filename: 'cli.zip',
        tempFile: 'C:\\Users\\First Last\\AppData\\Local\\Temp\\cli.zip',
        installDirectory: 'C:\\Users\\First Last\\project\\node_modules\\.bin_real',
        exists: () => binaryExists,
    })
    return { pkg, calls }
}

test('classifies only transient download failures as retryable', () => {
    for (const message of ['HTTP 408 from URL', 'HTTP 429 from URL', 'HTTP 500 from URL', 'socket hang up']) {
        assert.equal(isTransientDownloadError(new Error(message)), true, message)
    }

    const reset = new Error('read ECONNRESET')
    reset.code = 'ECONNRESET'
    assert.equal(isTransientDownloadError(reset), true)
    assert.equal(isTransientDownloadError(new Error('HTTP 404 from URL')), false)
})

test('retries transient failures with exponential backoff', async () => {
    const delays = []
    let attempts = 0

    const result = await downloadWithRetry(
        async () => {
            attempts++
            if (attempts < 4) {
                throw new Error('HTTP 503 from URL')
            }
            return 'downloaded'
        },
        {
            sleepFn: async (delayMs) => delays.push(delayMs),
        }
    )

    assert.equal(result, 'downloaded')
    assert.equal(attempts, 4)
    assert.deepEqual(delays, [1000, 2000, 4000])
})

test('does not retry permanent failures', async () => {
    let attempts = 0

    await assert.rejects(
        downloadWithRetry(async () => {
            attempts++
            throw new Error('HTTP 404 from URL')
        }),
        /HTTP 404/
    )
    assert.equal(attempts, 1)
})

test('patches the cargo-dist download call', () => {
    const patched = patchBinaryInstaller(GENERATED_INSTALLER)

    assert.match(patched, /downloadWithRetry\(\(\) => download\(this\.url\)/)
    assert.match(patched, /DOWNLOAD_MAX_ATTEMPTS = 4/)
    assert.match(patched, /DOWNLOAD_RETRY_BASE_DELAY_MS = 1000/)
})

test('passes the Windows unzip paths through the env, not as PowerShell arguments', async () => {
    await withServer(serveWholeBody, async (download) => {
        const { pkg, calls } = loadPatchedPackage({ binaryExists: true, download })

        await pkg.install(true)

        assert.equal(calls.length, 1)
        for (const arg of calls[0].args) {
            assert.doesNotMatch(arg, /First Last/)
        }
        assert.match(calls[0].args.at(-1), /-LiteralPath \$env:POSTHOG_CLI_ZIP -DestinationPath \$env:POSTHOG_CLI_DEST/)
        assert.equal(calls[0].options.env.POSTHOG_CLI_ZIP, pkg.tempFile)
        assert.equal(calls[0].options.env.POSTHOG_CLI_DEST, pkg.installDirectory)
    })
})

test('fails the install when the binary is missing after extraction', async () => {
    await withServer(serveWholeBody, async (download) => {
        const { pkg } = loadPatchedPackage({ binaryExists: false, download })

        await assert.rejects(pkg.install(true), /posthog-cli is missing from/)
    })
})

test('fails the install when the connection closes before the whole file arrives', async () => {
    // Without the patch the pipe never ends, nothing keeps node alive, and it exits 0 with no binary.
    const truncated = (_req, res) => {
        res.writeHead(200, { 'content-length': '1000' })
        res.write('only a part')
        setTimeout(() => res.socket.destroy(), 20)
    }
    await withServer(truncated, async (download) => {
        const { pkg, calls } = loadPatchedPackage({ binaryExists: true, download })

        await assert.rejects(pkg.install(true), /ended before the whole file arrived|aborted|ECONNRESET/)
        assert.equal(calls.length, 0, 'must not try to extract a partial archive')
    })
})

test('patches the npm archive and refreshes release checksums', () => {
    const root = mkdtempSync(join(tmpdir(), 'posthog-cli-patcher-test-'))

    try {
        const distributionDirectory = join(root, 'target', 'distrib')
        const packageDirectory = join(root, 'package')
        const archivePath = join(distributionDirectory, 'posthog-cli-npm-package.tar.gz')
        const checksumPath = join(distributionDirectory, 'sha256.sum')
        const manifestPath = join(root, 'dist-manifest.json')
        mkdirSync(distributionDirectory, { recursive: true })
        mkdirSync(packageDirectory)
        writeFileSync(join(packageDirectory, 'binary-install.js'), GENERATED_INSTALLER)
        execFileSync('tar', ['-czf', archivePath, '-C', root, 'package'])
        writeFileSync(checksumPath, `old-checksum *posthog-cli-npm-package.tar.gz\n`)
        writeFileSync(
            manifestPath,
            JSON.stringify({
                artifacts: {
                    'posthog-cli-npm-package.tar.gz': {
                        checksums: { sha256: 'old-checksum' },
                    },
                },
            })
        )

        patchCliNpmInstaller(distributionDirectory, manifestPath)

        const unpackDirectory = join(root, 'unpacked')
        mkdirSync(unpackDirectory)
        execFileSync('tar', ['-xzf', archivePath, '-C', unpackDirectory])
        assert.match(
            readFileSync(join(unpackDirectory, 'package', 'binary-install.js'), 'utf8'),
            /downloadWithRetry\(\(\) => download\(this\.url\)/
        )

        const checksum = createHash('sha256').update(readFileSync(archivePath)).digest('hex')
        assert.equal(readFileSync(checksumPath, 'utf8'), `${checksum} *posthog-cli-npm-package.tar.gz\n`)
        assert.equal(
            JSON.parse(readFileSync(manifestPath, 'utf8')).artifacts['posthog-cli-npm-package.tar.gz'].checksums.sha256,
            checksum
        )
    } finally {
        rmSync(root, { recursive: true, force: true })
    }
})
