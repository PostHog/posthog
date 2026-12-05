export interface SidebarSection {
    id: string
    name: string
    members: string[]
    collapsed?: boolean
}

export interface Arrangement {
    loose: string[]
    sections: SidebarSection[]
}

export type Drop = { kind: 'item'; section: string | null; index: number } | { kind: 'section'; index: number }

export type DropTarget =
    | { kind: 'item'; id: string; fraction: number }
    | { kind: 'section'; id: string; fraction: number; folded: boolean }

const HEADER_EDGE = 0.35

export function mergeWithPresent(stored: Arrangement, present: readonly string[]): Arrangement {
    const remaining = new Set(present)
    const sections = stored.sections.map((section) => ({
        ...section,
        members: section.members.filter((id) => remaining.delete(id)),
    }))
    const loose = stored.loose.filter((id) => remaining.delete(id))
    return { loose: [...remaining, ...loose], sections }
}

export function preserveUnavailable(next: Arrangement, stored: Arrangement, present: readonly string[]): Arrangement {
    const drawn = new Set(present)
    const sectionIds = new Set(next.sections.map((section) => section.id))
    const previousMembers = new Map(stored.sections.map((section) => [section.id, section.members]))
    return {
        loose: [
            ...next.loose,
            ...stored.loose.filter((id) => !drawn.has(id)),
            ...stored.sections
                .filter((section) => !sectionIds.has(section.id))
                .flatMap((section) => section.members.filter((id) => !drawn.has(id))),
        ],
        sections: next.sections.map((section) => ({
            ...section,
            members: [...section.members, ...(previousMembers.get(section.id) ?? []).filter((id) => !drawn.has(id))],
        })),
    }
}

export function membersOf(arrangement: Arrangement, section: string | null): string[] | undefined {
    return section === null ? arrangement.loose : arrangement.sections.find(({ id }) => id === section)?.members
}

export function locate(arrangement: Arrangement, id: string): { section: string | null; index: number } | undefined {
    const index = arrangement.loose.indexOf(id)
    if (index >= 0) {
        return { section: null, index }
    }
    for (const section of arrangement.sections) {
        const index = section.members.indexOf(id)
        if (index >= 0) {
            return { section: section.id, index }
        }
    }
    return undefined
}

export function dropForTarget(arrangement: Arrangement, kind: Drop['kind'], target: DropTarget): Drop | undefined {
    const offset = Number(target.fraction > 0.5)
    if (target.kind === 'item') {
        const position = kind === 'item' ? locate(arrangement, target.id) : undefined
        return position && { kind: 'item', section: position.section, index: position.index + offset }
    }

    const index = arrangement.sections.findIndex(({ id }) => id === target.id)
    if (index < 0) {
        return undefined
    }
    if (kind === 'section') {
        return { kind, index: index + offset }
    }
    if (index === 0 && target.fraction < HEADER_EDGE) {
        return { kind, section: null, index: arrangement.loose.length }
    }
    return { kind, section: target.id, index: target.folded ? arrangement.sections[index].members.length : 0 }
}

export function unchanged(arrangement: Arrangement, id: string, drop: Drop): boolean {
    if (drop.kind === 'section') {
        const index = arrangement.sections.findIndex((section) => section.id === id)
        return index >= 0 && (drop.index === index || drop.index === index + 1)
    }
    const from = locate(arrangement, id)
    return !!from && from.section === drop.section && (drop.index === from.index || drop.index === from.index + 1)
}

export function apply(arrangement: Arrangement, id: string, drop: Drop): Arrangement {
    if (unchanged(arrangement, id, drop)) {
        return arrangement
    }
    if (drop.kind === 'section') {
        const index = arrangement.sections.findIndex((section) => section.id === id)
        if (index < 0) {
            return arrangement
        }
        const sections = [...arrangement.sections]
        const [section] = sections.splice(index, 1)
        sections.splice(drop.index - Number(index < drop.index), 0, section)
        return { ...arrangement, sections }
    }
    const from = locate(arrangement, id)
    if (!from || !membersOf(arrangement, drop.section)) {
        return arrangement
    }
    const updateMembers = (members: string[], section: string | null): string[] => {
        if (section !== from.section && section !== drop.section) {
            return members
        }
        const next = [...members]
        if (section === from.section) {
            next.splice(from.index, 1)
        }
        if (section === drop.section) {
            next.splice(drop.index - Number(section === from.section && from.index < drop.index), 0, id)
        }
        return next
    }
    return {
        loose: updateMembers(arrangement.loose, null),
        sections: arrangement.sections.map((section) => ({
            ...section,
            members: updateMembers(section.members, section.id),
        })),
    }
}

export function ungroup(arrangement: Arrangement, id: string): Arrangement {
    const section = arrangement.sections.find((section) => section.id === id)
    return section
        ? {
              loose: [...arrangement.loose, ...section.members],
              sections: arrangement.sections.filter((section) => section.id !== id),
          }
        : arrangement
}
