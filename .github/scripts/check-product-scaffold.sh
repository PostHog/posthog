#!/usr/bin/env bash
# Warn when a commit introduces a product backend that hoglint.ledger does not
# record as passing Hoglint's Isolated level. Never blocks: the author may be
# mid-work, and CI holds the real gates (`hogli product:lint --all` against
# products/isolation_baseline.txt, and `hoglint compare`).
#
# Scoped to product backends that are new in this commit. Existing products are
# skipped outright. The script does not judge the level itself: it reads the
# `level:isolated` line that `hoglint check --write-ledger` writes, which
# `hogli product:bootstrap` runs as its last step.
set -uo pipefail

BASELINE=products/isolation_baseline.txt
LEDGER=hoglint.ledger
TAB=$'\t'

# Keyed on backend/, not on the product directory. Several directories under
# products/ hold only skills or scripts and are not Django products at all, and a
# frontend-only product has nothing to isolate. Keying on the backend also keeps
# the warning working when the backend arrives in a later commit than the
# directory it lands in.
new_backends=$(
    git diff --cached --name-only --diff-filter=A \
        | sed -n 's|^products/\([^/.][^/]*\)/backend/.*|\1|p' \
        | sort -u
)

for product in $new_backends; do
    # Backend already tracked, so this commit is not introducing it.
    git rev-parse -q --verify "HEAD:products/$product/backend" >/dev/null 2>&1 && continue
    # Reads the working tree, not the index: the ledger goes in a commit of its
    # own after the product, so the line is not staged with the product.
    [ -f "$LEDGER" ] && grep -q "^level:isolated${TAB}${product}${TAB}" "$LEDGER" && continue

    printf "\n\033[33mWarning: products/%s is a new product that %s does not record as isolated.\n" "$product" "$LEDGER"
    printf "  Run: hogli product:bootstrap %s\n" "$product"
    printf "  The scaffold produces a product that passes Hoglint's Isolated level from its\n"
    printf "  first commit, so its changes skip the full Django backend suite. A new product\n"
    printf "  that does not pass fails 'hogli product:lint --all', and %s\n" "$BASELINE"
    printf "  only shrinks, so it cannot be listed there.\033[0m\n\n"
done
