import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { createWriteStream, mkdtemp, mkdtempSync, mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, sep } from 'node:path'
import { Readable } from 'node:stream'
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
            sink.on("close", () => {
              if (this.zipExt === ".tar.gz") {
                const result = spawnSync("tar", ["xf", tempFile, "-C", this.installDirectory]);
                if (result.status == 0) {
                  resolve();
                } else {
                  reject(result.error || new Error(\`tar failed: \${result.status}\`));
                }
              } else if (this.zipExt === ".zip") {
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
                if (result.status == 0) {
                  resolve();
                } else {
                  reject(result.error || new Error(\`unzip failed: \${result.status}\`));
                }
              } else {
                reject(
                  new Error(\`Unrecognized file extension: \${this.zipExt}\`),
                );
              }
            });
          });
        });
      })
      .then(() => {
        if (!suppressLogs) {
          console.error(\`\${this.name} has been installed!\`);
        }
      });
  }
}
`

function loadPatchedPackage({
    binaryExists,
    tmpRoot = tmpdir(),
    zipExt = '.zip',
    spawnResult = { status: 0 },
    rmSyncFn = rmSync,
}) {
    const calls = []
    const Package = new Function(
        'require',
        'download',
        'spawnSync',
        'mkdtemp',
        'createWriteStream',
        'rmSync',
        'tmpDir',
        'sep',
        'join',
        `${patchBinaryInstaller(GENERATED_INSTALLER)}\nreturn Package`
    )(
        () => ({}),
        async () => Readable.from([Buffer.from('archive-payload')]),
        (command, args, options) => {
            calls.push({ command, args, options })
            return spawnResult
        },
        mkdtemp,
        createWriteStream,
        rmSyncFn,
        tmpRoot,
        sep,
        join
    )
    const pkg = Object.assign(new Package(), {
        name: 'posthog-cli',
        filename: 'First Last cli.zip',
        zipExt,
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
    const tempParent = mkdtempSync(join(tmpdir(), 'posthog-cli-env-test-'))

    try {
        const { pkg, calls } = loadPatchedPackage({ binaryExists: true, tmpRoot: tempParent })

        await pkg.install(true)

        assert.equal(calls.length, 1)
        for (const arg of calls[0].args) {
            assert.doesNotMatch(arg, /First Last/)
        }
        assert.match(calls[0].args.at(-1), /-LiteralPath \$env:POSTHOG_CLI_ZIP -DestinationPath \$env:POSTHOG_CLI_DEST/)
        assert.ok(calls[0].options.env.POSTHOG_CLI_ZIP.startsWith(tempParent))
        assert.ok(calls[0].options.env.POSTHOG_CLI_ZIP.endsWith(pkg.filename))
        assert.equal(calls[0].options.env.POSTHOG_CLI_DEST, pkg.installDirectory)
        assert.deepEqual(readdirSync(tempParent), [])
    } finally {
        rmSync(tempParent, { recursive: true, force: true })
    }
})

test('fails the install when the binary is missing after extraction', async () => {
    const tempParent = mkdtempSync(join(tmpdir(), 'posthog-cli-missing-test-'))

    try {
        const { pkg } = loadPatchedPackage({ binaryExists: false, tmpRoot: tempParent })

        await assert.rejects(pkg.install(true), /posthog-cli is missing from/)
        assert.deepEqual(readdirSync(tempParent), [])
    } finally {
        rmSync(tempParent, { recursive: true, force: true })
    }
})

test('removes the downloaded tarball temp directory on extraction failure', async () => {
    const tempParent = mkdtempSync(join(tmpdir(), 'posthog-cli-fail-cleanup-test-'))

    try {
        const enoent = Object.assign(new Error('spawnSync tar ENOENT'), { code: 'ENOENT' })
        const { pkg } = loadPatchedPackage({
            binaryExists: false,
            tmpRoot: tempParent,
            zipExt: '.tar.gz',
            spawnResult: { status: null, error: enoent },
        })

        await assert.rejects(pkg.install(true), /spawnSync tar ENOENT/)
        assert.deepEqual(readdirSync(tempParent), [])
    } finally {
        rmSync(tempParent, { recursive: true, force: true })
    }
})

test('preserves the original extraction error when temp directory cleanup throws', async () => {
    const tempParent = mkdtempSync(join(tmpdir(), 'posthog-cli-cleanup-throws-err-test-'))

    try {
        const enoent = Object.assign(new Error('spawnSync tar ENOENT'), { code: 'ENOENT' })
        let cleanupAttempts = 0
        const { pkg } = loadPatchedPackage({
            binaryExists: false,
            tmpRoot: tempParent,
            zipExt: '.tar.gz',
            spawnResult: { status: null, error: enoent },
            rmSyncFn: () => {
                cleanupAttempts++
                throw Object.assign(new Error('EBUSY: resource busy or locked'), { code: 'EBUSY' })
            },
        })

        await assert.rejects(pkg.install(true), /spawnSync tar ENOENT/)
        assert.equal(cleanupAttempts, 1)
    } finally {
        rmSync(tempParent, { recursive: true, force: true })
    }
})

test('does not fail a successful install when temp directory cleanup throws', async () => {
    const tempParent = mkdtempSync(join(tmpdir(), 'posthog-cli-cleanup-throws-ok-test-'))

    try {
        let cleanupAttempts = 0
        const { pkg } = loadPatchedPackage({
            binaryExists: true,
            tmpRoot: tempParent,
            rmSyncFn: () => {
                cleanupAttempts++
                throw Object.assign(new Error('EBUSY: resource busy or locked'), { code: 'EBUSY' })
            },
        })

        await pkg.install(true)
        assert.equal(cleanupAttempts, 1)
    } finally {
        rmSync(tempParent, { recursive: true, force: true })
    }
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
