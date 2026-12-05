import sys
import json
import time

import pytest

from change_prover import scan as scanner

PNPM_BASE = """lockfileVersion: '9.0'

importers:

  .:
    dependencies:
      left-pad:
        specifier: ^1.3.0
        version: 1.3.0

packages:

  '@scope/kept@1.0.0':
    resolution: {integrity: sha512-aaaa}

  left-pad@1.3.0:
    resolution: {integrity: sha512-bbbb}
    peerDependencies:
      '@scope/kept': ^1.0.0

snapshots:

  left-pad@1.3.0(@scope/kept@1.0.0):
    dependencies:
      '@scope/kept': 1.0.0
"""
PNPM_HEAD = PNPM_BASE.replace(
    "  left-pad@1.3.0:\n    resolution: {integrity: sha512-bbbb}",
    "  '@scope/added@2.0.0-beta.1':\n    resolution: {integrity: sha512-cccc}\n\n"
    "  tarball-dep@https://example.com/tarball-dep.tgz:\n    resolution: {tarball: https://example.com/tarball-dep.tgz}\n\n"
    "  renamed-tarball@1.0.0:\n    resolution: {integrity: sha512-eeee, tarball: https://example.com/renamed.tgz}\n\n"
    "  left-pad@1.3.1:\n    resolution: {integrity: sha512-dddd}",
).replace("left-pad@1.3.0(@scope/kept@1.0.0)", "left-pad@1.3.1(@scope/kept@1.0.0)")

UV_BASE = """version = 1

[[package]]
name = "kept"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "bumped"
version = "2.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "local-project"
version = "0.1.0"
source = { editable = "." }
"""
UV_HEAD = (
    UV_BASE.replace('version = "2.0.0"', 'version = "2.1.0"')
    + """
[[package]]
name = "from-git"
version = "3.0.0"
source = { git = "https://example.com/from-git.git?rev=abc#abc" }
"""
)

CARGO_BASE = """version = 4

[[package]]
name = "kept"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "workspace-member"
version = "0.1.0"
"""
CARGO_HEAD = (
    CARGO_BASE
    + """
[[package]]
name = "added"
version = "0.4.2"
source = "registry+https://github.com/rust-lang/crates.io-index"

[[package]]
name = "from-git"
version = "0.1.0"
source = "git+https://example.com/from-git.git#abc"
"""
)

GO_BASE = """module example.com/service

go 1.24

require (
\texample.com/kept v1.0.0
\texample.com/bumped v1.2.0 // indirect
)

replace example.com/kept => ../kept
"""
GO_HEAD = (
    GO_BASE.replace("bumped v1.2.0", "bumped v1.3.0").replace(
        "\texample.com/kept v1.0.0\n", "\texample.com/kept v1.0.0\n\texample.com/added/v2 v2.0.1\n"
    )
    + "\nrequire example.com/single v0.0.0-20260101000000-abcdefabcdef\n"
    + "\nrequire\t(\n\texample.com/tabbed v1.0.1\n)\n"
    + "\nreplace example.com/kept v1.0.0 => example.com/fork v1.0.2\n"
)

PNPM_V5_BASE = """lockfileVersion: 5.4

packages:

  /kept/1.0.0:
    resolution: {integrity: sha512-aaaa}
"""
PNPM_V5_HEAD = (
    PNPM_V5_BASE
    + """
  /@scope/added/2.0.0_react@18.2.0:
    resolution: {integrity: sha512-bbbb}
"""
)


PNPM_BOOT = """---
lockfileVersion: '9.0'

importers:

  .:
    packageManagerDependencies:
      pnpm:
        specifier: 12.23.0
        version: 12.23.0

packages:

  pnpm@12.23.0:
    resolution: {integrity: sha512-cccc}

---
"""
PNPM_ADDED = {
    ("npm", "@scope/added", "2.0.0-beta.1", ""),
    ("npm", "left-pad", "1.3.1", ""),
    ("npm", "tarball-dep", "https://example.com/tarball-dep.tgz", '{"tarball": "https://example.com/tarball-dep.tgz"}'),
    (
        "npm",
        "renamed-tarball",
        "1.0.0",
        '{"integrity": "sha512-eeee", "tarball": "https://example.com/renamed.tgz"}',
    ),
}


@pytest.mark.parametrize(
    "filename,base,head,expected",
    [
        ("pnpm-lock.yaml", PNPM_BASE, PNPM_HEAD, PNPM_ADDED),
        ("pnpm-lock.yaml", PNPM_BASE, PNPM_HEAD.replace("\npackages:\n", "\npackages: # comment\n"), PNPM_ADDED),
        ("pnpm-lock.yaml", PNPM_BASE, PNPM_BOOT + PNPM_HEAD, PNPM_ADDED | {("npm", "pnpm", "12.23.0", "")}),
        ("pnpm-lock.yaml", "", PNPM_BASE, {("npm", "@scope/kept", "1.0.0", ""), ("npm", "left-pad", "1.3.0", "")}),
        ("pnpm-lock.yaml", PNPM_V5_BASE, PNPM_V5_HEAD, {("npm", "@scope/added", "2.0.0", "")}),
        (
            "uv.lock",
            UV_BASE,
            UV_HEAD,
            {
                ("pypi", "bumped", "2.1.0", ""),
                ("pypi", "from-git", "3.0.0", '{"git": "https://example.com/from-git.git?rev=abc#abc"}'),
            },
        ),
        (
            "Cargo.lock",
            CARGO_BASE,
            CARGO_HEAD,
            {
                ("crates", "added", "0.4.2", ""),
                ("crates", "from-git", "0.1.0", "git+https://example.com/from-git.git#abc"),
            },
        ),
        (
            "go.mod",
            GO_BASE,
            GO_HEAD,
            {
                ("go", "example.com/bumped", "v1.3.0", ""),
                ("go", "example.com/added/v2", "v2.0.1", ""),
                ("go", "example.com/single", "v0.0.0-20260101000000-abcdefabcdef", ""),
                ("go", "example.com/tabbed", "v1.0.1", ""),
                ("go", "example.com/fork", "v1.0.2", ""),
            },
        ),
    ],
)
def test_added_packages_are_the_releases_new_to_the_head_lockfile(filename, base, head, expected):
    added = scanner.added_packages(filename, base, head)

    assert {(package.ecosystem, package.name, package.version, package.source) for package in added} == expected


@pytest.mark.parametrize(
    "lockfile,package,line",
    [
        (PNPM_HEAD, ("npm", "@scope/added", "2.0.0-beta.1"), 16),
        (PNPM_HEAD, ("npm", "left-pad", "1.3.1"), 25),
        (UV_HEAD, ("pypi", "bumped", "2.1.0"), 9),
        (CARGO_HEAD, ("crates", "added", "0.4.2"), 13),
        (GO_HEAD, ("go", "example.com/bumped", "v1.3.0"), 8),
        (GO_HEAD, ("go", "example.com/single", "v0.0.0-20260101000000-abcdefabcdef"), 13),
        (GO_HEAD, ("go", "example.com/fork", "v1.0.2"), 19),
    ],
)
def test_a_finding_points_at_the_lockfile_line_that_adds_the_package(lockfile, package, line):
    assert scanner.line_of(lockfile, scanner.Package(*package)) == line


def test_code_scanning_gets_one_result_per_rule_of_a_high_risk_package():
    flagged = scanner.Package("npm", "left-pad", "1.3.1")
    findings = [
        scanner.Finding(flagged, "high_risk", 8.0, ("npm-install-script", "shady-links")),
        scanner.Finding(scanner.Package("pypi", "bumped", "2.1.0"), "suspicious", 4.0, ("shady-links",)),
        scanner.Finding(scanner.Package("crates", "added", "0.4.2"), "not_scanned", 0.0, ()),
    ]

    run = json.loads(scanner.sarif_output(findings, {flagged: scanner.Location("pnpm-lock.yaml", 22)}))["runs"][0]

    assert [
        (result["ruleId"], result["level"], result["locations"][0]["physicalLocation"]) for result in run["results"]
    ] == [
        (rule, "warning", {"artifactLocation": {"uri": "pnpm-lock.yaml"}, "region": {"startLine": 22}})
        for rule in ("npm/npm-install-script", "npm/shady-links")
    ]


@pytest.mark.parametrize(
    "ecosystem,name,version,scannable",
    [
        ("npm", "@scope/name", "1.2.3", True),
        ("npm", "JSONStream", "1.3.5", True),
        ("pypi", "typing-extensions", "4.12.2.post1", True),
        ("crates", "serde_json", "1.0.0+build.1", True),
        ("go", "golang.org/x/net", "v0.48.0", True),
        ("go", "example.com/-flag/module", "v1.0.0", False),
        ("go", "example.com/module", "1.0.0", False),
        ("npm", "tarball-dep", "https://example.com/tarball-dep.tgz", False),
        ("npm", "--no-sandbox", "1.0.0", False),
        ("pypi", "name", "--no-sandbox", False),
        ("npm", "../outside", "1.0.0", False),
        ("pypi", "@scope/name", "1.0.0", False),
    ],
)
def test_only_a_registry_name_and_version_reach_the_scanner(ecosystem, name, version, scannable):
    assert scanner.Package(ecosystem, name, version).scannable is scannable


LEFT_PAD = scanner.Package("npm", "left-pad", "1.3.1")
TARBALL = scanner.Package("npm", "tarball-dep", "https://example.com/tarball-dep.tgz")


@pytest.mark.parametrize(
    "labels,skipped,clean",
    [
        ([], [], True),
        (["no_risks_detected", "low", "suspicious"], [], True),
        (["no_risks_detected", "high_risk"], [], False),
        (["no_risks_detected", "not_scanned"], [], False),
        (["no_risks_detected", "a_label_from_a_later_guarddog"], [], False),
        (["no_risks_detected"], [TARBALL], False),
    ],
)
def test_the_gate_is_clean_only_when_every_added_package_was_scanned_below_high_risk(labels, skipped, clean):
    findings = [scanner.Finding(LEFT_PAD, label, 0.0, ()) for label in labels]

    assert scanner.is_clean(findings, skipped) is clean


def test_a_package_from_outside_the_registry_is_not_scanned_under_its_registry_name():
    assert not scanner.Package("crates", "itoa", "1.0.15", "git+https://example.com/itoa.git#abc").scannable


@pytest.mark.parametrize(
    "errors,label",
    [
        ({}, "no_risks_detected"),
        ({"npm-install-script": "rule failed to run"}, "not_scanned"),
    ],
)
def test_a_package_that_makes_a_rule_fail_is_not_scanned(monkeypatch, errors, label):
    report = {"errors": errors, "results": {}, "risk_score": {"label": "no_risks_detected", "score": 0.0}}
    monkeypatch.setattr(scanner, "GUARDDOG", [sys.executable, "-c", f"print({json.dumps(report)!r})"])

    finding = scanner.scan(scanner.Package("npm", "left-pad", "1.3.1"), deadline=float("inf"))

    assert finding.label == label


def test_a_package_left_when_the_batch_deadline_passes_is_not_scanned(monkeypatch):
    monkeypatch.setattr(scanner, "GUARDDOG", [sys.executable, "-c", "raise SystemExit('guarddog must not run')"])

    finding = scanner.scan(scanner.Package("npm", "left-pad", "1.3.1"), deadline=0.0)

    assert finding.label == "not_scanned"


def test_a_release_that_cannot_be_downloaded_yet_is_scanned_again(monkeypatch, tmp_path):
    attempts = tmp_path / "attempts"
    ok = {"errors": {}, "results": {}, "risk_score": {"label": "no_risks_detected", "score": 0.0}}
    failed = {**ok, "errors": {"download-package": "not found"}}
    code = (
        "import json, pathlib\n"
        f"attempts = pathlib.Path({str(attempts)!r})\n"
        "attempts.open('a').write('x')\n"
        f"print(json.dumps({failed!r} if len(attempts.read_text()) < 2 else {ok!r}))"
    )
    monkeypatch.setattr(scanner, "GUARDDOG", [sys.executable, "-c", code])
    monkeypatch.setattr(scanner, "DOWNLOAD_RETRY_SECONDS", 0)

    finding = scanner.scan(scanner.Package("pypi", "posthoganalytics", "8.2.0"), deadline=float("inf"))

    assert finding.label == "no_risks_detected"
    assert attempts.read_text() == "xx"


def test_a_failed_download_is_not_retried_when_the_retry_would_pass_the_batch_deadline(monkeypatch, tmp_path):
    attempts = tmp_path / "attempts"
    failed = {"errors": {"download-package": "not found"}, "results": {}, "risk_score": {"label": "", "score": 0.0}}
    code = f"import json, pathlib\npathlib.Path({str(attempts)!r}).open('a').write('x')\nprint(json.dumps({failed!r}))"
    monkeypatch.setattr(scanner, "GUARDDOG", [sys.executable, "-c", code])

    def refuse_to_sleep(seconds):
        raise AssertionError(f"slept {seconds}s past the batch deadline")

    monkeypatch.setattr(scanner.time, "sleep", refuse_to_sleep)

    deadline = time.monotonic() + scanner.DOWNLOAD_RETRY_SECONDS / 2
    finding = scanner.scan(scanner.Package("pypi", "posthoganalytics", "8.2.0"), deadline=deadline)

    assert finding.label == "not_scanned"
    assert attempts.read_text() == "x"
