import type { ReactElement } from 'react'
import { StyleSheet, View } from 'react-native'

import type { ReportView } from '@/model/types'
import { Eyebrow } from '@/ui/Eyebrow'

import { HeadlineTitle } from '../HeadlineTitle'
import { ReportByline } from '../ReportByline'

interface DetailsHeaderProps {
    report: ReportView
}

export function DetailsHeader({ report }: DetailsHeaderProps): ReactElement {
    return (
        <View>
            <Eyebrow>Full report</Eyebrow>
            <View style={styles.headline}>
                <HeadlineTitle headline={report.headline} accent={report.accent} />
            </View>
            <ReportByline report={report} />
        </View>
    )
}

const styles = StyleSheet.create({
    headline: {
        marginTop: 8,
    },
})
