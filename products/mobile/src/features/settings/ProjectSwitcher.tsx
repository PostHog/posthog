import { type ReactElement, useState } from 'react'
import { Text, View } from 'react-native'

import { useAuthStore } from '@/auth/authStore'
import { ProjectSheet } from '@/features/projects/ProjectSheet'
import { track } from '@/lib/analytics'
import { ChevronRightIcon } from '@/ui/icons/ChevronRightIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { iconSizes, type } from '@/ui/tokens'

import { SettingsGroup } from './SettingsGroup'

export function ProjectSwitcher(): ReactElement {
    const styles = useStyles()
    const colors = useColors()
    const project = useAuthStore((state) => state.projects.find((candidate) => candidate.id === state.projectId))
    const [open, setOpen] = useState(false)
    return (
        <>
            <SettingsGroup title="Project" testID="settings-projects">
                <Pressable44
                    onPress={() => {
                        track('mobile_project_picker_opened')
                        setOpen(true)
                    }}
                    accessibilityHint="Switch project"
                    pressedBackground={colors.background}
                    style={styles.row}
                    testID="settings-switch-project"
                >
                    <View style={styles.labels}>
                        <Text numberOfLines={1} style={styles.name}>
                            {project?.name ?? 'Choose a project'}
                        </Text>
                        {project && (
                            <Text numberOfLines={1} style={styles.organization}>
                                {project.organizationName}
                            </Text>
                        )}
                    </View>
                    <ChevronRightIcon size={iconSizes.inline} color={colors.secondary} />
                </Pressable44>
            </SettingsGroup>
            <ProjectSheet
                visible={open}
                onClose={() => setOpen(false)}
                onSelect={(id) => {
                    useAuthStore.getState().selectProject(id, 'settings')
                    setOpen(false)
                }}
            />
        </>
    )
}

const useStyles = createStyles(({ colors }) => ({
    row: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: 12,
        minHeight: 56,
        paddingHorizontal: 16,
        paddingVertical: 8,
    },
    labels: { flex: 1 },
    name: { ...type.bodyStrong, color: colors.ink },
    organization: { ...type.meta, color: colors.secondary },
}))
