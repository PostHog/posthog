import { zipSync, strToU8 } from 'fflate'
import * as fs from 'node:fs/promises'
import * as os from 'node:os'
import * as path from 'node:path'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { ContextMillResource } from '@/resources/manifest-types'

vi.mock('@/resources/internals', () => ({
    fetchContextMillResources: vi.fn(),
    filterValidEntries: vi.fn((entries: ContextMillResource[]) => entries),
    loadManifestFromArchive: vi.fn(),
}))

import { installSkill, listSkills } from '@/cli/skills'
import { fetchContextMillResources, loadManifestFromArchive } from '@/resources/internals'

const skillZip = zipSync({
    'SKILL.md': strToU8('# Test skill\n'),
})

function skillEntry(id: string): ContextMillResource {
    return {
        id,
        name: 'Test skill',
        uri: `context-mill://skills/${id}`,
        file: 'test-skill.zip',
        resource: {
            mimeType: 'text/markdown',
            description: 'A test skill',
            text: '# Test skill',
        },
    }
}

function mockSkillArchive(entries: ContextMillResource[]): void {
    vi.mocked(fetchContextMillResources).mockResolvedValue({ 'test-skill.zip': skillZip })
    vi.mocked(loadManifestFromArchive).mockReturnValue({ version: '1', resources: entries })
}

describe('CLI skill installer', () => {
    beforeEach(() => {
        vi.mocked(fetchContextMillResources).mockReset()
        vi.mocked(loadManifestFromArchive).mockReset()
    })

    it.each([
        [undefined, ['.agents', 'skills']],
        ['.claude/skills', ['.claude', 'skills']],
    ])('installs a skill with skillsDir %s under %j', async (skillsDir, folder) => {
        const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'posthog-cli-skills-'))
        mockSkillArchive([skillEntry('test-skill')])

        const result = await installSkill('test-skill', { cwd: dir, skillsDir })

        expect(result).toEqual({
            id: 'test-skill',
            directory: path.join(dir, ...folder, 'test-skill'),
            fileCount: 1,
        })
        await expect(fs.readFile(path.join(result.directory, 'SKILL.md'), 'utf-8')).resolves.toBe('# Test skill\n')
    })

    it("installs a skill's former id as the skill, and lists only the skill", async () => {
        const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'posthog-cli-skills-'))
        mockSkillArchive([skillEntry('test-skill'), { ...skillEntry('old-skill'), aliasOf: 'test-skill' }])

        const result = await installSkill('old-skill', { cwd: dir })
        const listed = await listSkills()

        expect(result.directory).toBe(path.join(dir, '.agents', 'skills', 'test-skill'))
        expect(listed.map((skill) => skill.id)).toEqual(['test-skill'])
    })

    it('rejects skill IDs that escape .agents/skills', async () => {
        const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'posthog-cli-skills-'))
        mockSkillArchive([skillEntry('../../../outside')])

        await expect(installSkill('../../../outside', { cwd: dir, force: true })).rejects.toThrow('Invalid skill ID')
        await expect(fs.access(path.join(dir, 'outside'))).rejects.toMatchObject({ code: 'ENOENT' })
    })

    it('refuses a skillsDir outside the working directory', async () => {
        const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'posthog-cli-skills-'))
        const repo = path.join(dir, 'repo')
        await fs.mkdir(repo)
        mockSkillArchive([skillEntry('test-skill')])

        await expect(installSkill('test-skill', { cwd: repo, skillsDir: '../skills' })).rejects.toThrow(
            'Refusing to write outside'
        )
        await expect(fs.access(path.join(dir, 'skills'))).rejects.toMatchObject({ code: 'ENOENT' })
    })

    it('refuses to follow a symlinked .agents directory out of the working directory', async () => {
        const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'posthog-cli-skills-'))
        const outside = await fs.mkdtemp(path.join(os.tmpdir(), 'posthog-cli-outside-'))
        await fs.symlink(outside, path.join(dir, '.agents'))
        mockSkillArchive([skillEntry('test-skill')])

        await expect(installSkill('test-skill', { cwd: dir })).rejects.toThrow('Refusing to write outside')
        await expect(fs.readdir(outside)).resolves.toEqual([])
    })
})
