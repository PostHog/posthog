import './AnnotationsPopover.scss'

import { useActions, useValues } from 'kea'

import { IconPencil, IconTrash } from '@posthog/icons'

import { LazyTextContent } from 'lib/components/RichContentEditor/LazyRichContent'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonBadge } from 'lib/lemon-ui/LemonBadge/LemonBadge'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { humanFriendlyDetailedTime } from 'lib/utils/datetime'
import { fullName } from 'lib/utils/strings'
import { shortTimeZone } from 'lib/utils/timezones'
import { userLogic } from 'scenes/userLogic'

import { annotationsModel } from '~/models/annotationsModel'
import { AnnotationType } from '~/types'

import { annotationsOverlayLogic } from './annotationsOverlayLogic'
import { QuillAnnotationCard } from './QuillAnnotationCard'

interface AnnotationCardProps {
    annotation: AnnotationType
    scopeName: string
    onEdit: (annotation: AnnotationType) => void
}

export function AnnotationCard({ annotation, scopeName, onEdit }: AnnotationCardProps): JSX.Element {
    const { timezone, readOnly } = useValues(annotationsOverlayLogic)
    const { deleteAnnotation } = useActions(annotationsModel)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const { user: currentUser } = useValues(userLogic)

    const isSystemAnnotation = annotation.id === -1 || annotation.id === -2
    const heading = `${annotation.date_marker?.format('MMM DD, YYYY h:mm A')} (${shortTimeZone(timezone)}) – ${
        scopeName
    }-level`
    const author =
        annotation.creation_type === 'GIT' ? { first_name: 'GitHub automation' } : (annotation.created_by ?? undefined)
    const authorName = fullName(author)
    const authorEmail = author && 'email' in author ? author.email : undefined
    const authorLabel =
        authorEmail && currentUser?.email === authorEmail ? 'you' : authorName || authorEmail || 'an unknown user'
    const createdAt = humanFriendlyDetailedTime(annotation.created_at, 'MMMM DD, YYYY', 'h:mm A')
    const editable = !isSystemAnnotation && !readOnly
    const handleEdit = (): void => onEdit(annotation)
    const handleDelete = (): void => deleteAnnotation(annotation)

    if (todayRailNav) {
        return (
            <QuillAnnotationCard
                heading={heading}
                emoji={annotation.emoji}
                content={annotation.content ?? ''}
                isSystemAnnotation={isSystemAnnotation}
                author={{ name: authorName, email: authorEmail, label: authorLabel }}
                createdAt={createdAt}
                onEdit={editable ? handleEdit : undefined}
                onDelete={editable ? handleDelete : undefined}
            />
        )
    }

    return (
        <li
            className={`AnnotationCard flex flex-col w-full p-3 rounded border list-none ${
                isSystemAnnotation ? 'border-primary/30 bg-primary/5' : ''
            }`}
        >
            <div className="flex items-center gap-2">
                {annotation.emoji && <span className="text-lg leading-none shrink-0">{annotation.emoji}</span>}
                <h5 className="grow m-0 text-secondary">{heading}</h5>
                {editable && (
                    <>
                        <LemonButton
                            size="small"
                            icon={<IconPencil />}
                            tooltip="Edit this annotation"
                            onClick={handleEdit}
                            noPadding
                        />
                        <LemonButton
                            size="small"
                            icon={<IconTrash />}
                            tooltip="Delete this annotation"
                            onClick={handleDelete}
                            noPadding
                        />
                    </>
                )}
            </div>
            <div className="mt-1 flex items-center gap-3">
                {isSystemAnnotation && (
                    <LemonBadge status="primary" size="small" className="flex-shrink-0" content="PostHog" />
                )}
                <LazyTextContent text={annotation.content ?? ''} data-attr="annotation-overlay-rendered-content" />
            </div>
            {!isSystemAnnotation && (
                <div className="leading-6 mt-2 flex flex-row items-center justify-between">
                    <div>
                        <ProfilePicture
                            user={author}
                            showName
                            size="md"
                            type={annotation.creation_type === 'GIT' ? 'bot' : 'person'}
                        />{' '}
                        • {createdAt}
                    </div>
                </div>
            )}
        </li>
    )
}
