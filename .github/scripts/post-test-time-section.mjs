#!/usr/bin/env node
// Posts the test time section of the shared CI report. check_test_time.py writes the
// section, so the wording lives in one place.
//
// Usage: node post-test-time-section.mjs <section.json>
import fs from 'node:fs'

import {
    clearSectionIfPresent,
    postSection,
    updateSectionIfPresent,
} from '../../frontend/bin/ci-report/update-ci-report.mjs'

const SECTION_ID = 'test-time'

const [sectionPath] = process.argv.slice(2)
if (!sectionPath || !fs.existsSync(sectionPath)) {
    // A failed check writes no section. An earlier warning is then out of date, but not resolved.
    await updateSectionIfPresent({
        id: SECTION_ID,
        status: 'info',
        summary: 'not measured',
        body: 'This run could not time the new tests.',
    })
} else {
    const section = JSON.parse(fs.readFileSync(sectionPath, 'utf8'))
    if (section.status === 'warn') {
        await postSection({ id: SECTION_ID, ...section })
    } else {
        await clearSectionIfPresent({ id: SECTION_ID, summary: section.summary, body: section.body })
    }
}
