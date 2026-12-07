#!/usr/bin/env bash
set -euo pipefail

# Regenerate storybook-timings.json from JUnit artifacts of one or more CI runs.
#
# Usage:
#   ./update-storybook-timings.sh                        # uses latest successful master run
#   ./update-storybook-timings.sh <run-id> [<run-id>...]  # uses specific runs
#
# Master pushes run chromium and the nightly scheduled run runs webkit and firefox,
# so a full refresh passes runs of each. Pass runs newest first: each browser's timing is the
# mean over every run that ran it, and its newest run decides which story files stay listed.
# A browser that none of the runs covers keeps the timings already in the manifest.
#
# Requires: gh CLI (authenticated), python3

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUTPUT="$SCRIPT_DIR/storybook-timings.json"
TMPDIR=$(mktemp -d)
trap 'rm -rf "$TMPDIR"' EXIT

if [ "$#" -gt 0 ]; then
    RUN_IDS=("$@")
    echo "Using runs ${RUN_IDS[*]}..."
else
    echo "Finding latest successful storybook CI run on master..."
    RUN_ID=$(gh run list \
        -w ci-storybook.yml \
        -s completed \
        --json databaseId,conclusion,headBranch \
        -L 20 \
        --jq '[.[] | select(.conclusion == "success" and .headBranch == "master")][0].databaseId')

    if [ -z "$RUN_ID" ] || [ "$RUN_ID" = "null" ]; then
        echo "ERROR: No successful master run found" >&2
        exit 1
    fi
    echo "Found run $RUN_ID"
    RUN_IDS=("$RUN_ID")
fi

echo "Downloading JUnit artifacts..."
for RUN_ID in "${RUN_IDS[@]}"; do
    # Without pagination the API returns only the first 30 artifacts, which drops whole shards.
    ARTIFACT_NAMES=$(gh api --paginate "repos/{owner}/{repo}/actions/runs/$RUN_ID/artifacts?per_page=100" \
        --jq '.artifacts[] | select(.name | startswith("junit-results-storybook-")) | .name')

    if [ -z "$ARTIFACT_NAMES" ]; then
        echo "ERROR: No JUnit artifacts found for run $RUN_ID" >&2
        echo "Make sure the run used --junit and has JEST_JUNIT_SUITE_NAME='{filepath}'" >&2
        exit 1
    fi

    while IFS= read -r name; do
        gh run download "$RUN_ID" -n "$name" -D "$TMPDIR/$RUN_ID/$name"
    done <<< "$ARTIFACT_NAMES"
done

echo "Extracting timings from JUnit XML..."
python3 - "$TMPDIR" "$OUTPUT" "${RUN_IDS[@]}" <<'EOF'
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from statistics import mean

tmpdir, output = Path(sys.argv[1]), Path(sys.argv[2])
run_ids = sys.argv[3:]

# browser -> story file -> seconds measured in each run that ran the browser
samples: dict[str, dict[str, list[float]]] = {}
# The first run that measured a browser decides which story files it keeps. The caller passes runs
# newest first, so a story file that was deleted after an older run leaves the manifest.
members: dict[str, set[str]] = {}

for run_id in run_ids:
    measured: dict[str, set[str]] = {}
    for xml_file in sorted((tmpdir / run_id).rglob('junit.xml')):
        # Artifact dir name: junit-results-storybook-{browser}-{shard}
        browser = xml_file.parent.name.split('storybook-')[1].rsplit('-', 1)[0]
        for suite in ET.parse(xml_file).getroot().findall('.//testsuite'):
            # Paths are relative from common/storybook/, e.g. ../../frontend/src/...
            filepath = re.sub(r'^(\.\./)+', '', suite.get('name', ''))
            if not filepath.endswith('.stories.tsx'):
                continue
            samples.setdefault(browser, {}).setdefault(filepath, []).append(float(suite.get('time', 0)))
            measured.setdefault(browser, set()).add(filepath)
    for browser, files in measured.items():
        members.setdefault(browser, files)

timings: dict[str, dict[str, float]] = {}
for browser, per_file in samples.items():
    for filepath in members[browser]:
        timings.setdefault(filepath, {})[browser] = round(mean(per_file[filepath]), 3)

if not timings:
    print('ERROR: No test timings found in JUnit artifacts', file=sys.stderr)
    print('Check that JEST_JUNIT_SUITE_NAME is set to "{filepath}"', file=sys.stderr)
    sys.exit(1)

previous = json.loads(output.read_text()) if output.exists() else {}
for filepath, per_browser in previous.items():
    if filepath not in timings:
        continue
    for browser, seconds in per_browser.items():
        if browser not in samples:
            timings[filepath][browser] = seconds

with open(output, 'w') as f:
    json.dump(timings, f, sort_keys=True, indent=2)
    f.write('\n')

counts = ', '.join(
    f'{sum(1 for v in timings.values() if browser in v)} {browser}'
    for browser in sorted({b for v in timings.values() for b in v})
)
runs_per_browser = ', '.join(
    f'{browser} from {max(len(v) for v in per_file.values())} run(s)' for browser, per_file in sorted(samples.items())
)
print(f'Wrote {len(timings)} test files ({counts}; {runs_per_browser}) to {output}')
EOF
