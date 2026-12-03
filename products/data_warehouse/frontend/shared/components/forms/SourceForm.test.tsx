import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import api from 'lib/api'

import { initKeaTests } from '~/test/init'

import {
    SourceConfigResponseApi,
    SourceFieldInputConfigApi,
    SourceFieldSelectConfigApi,
    SourceFieldSwitchGroupConfigApi,
} from 'products/warehouse_sources/frontend/generated/api.schemas'

import SourceFormContainer, { LOCKED_FIELD_REASON, sourceFieldToElement } from './SourceForm'

// The two field types that carry a caption, both routed through the same caption-to-help contract.
type CaptionField = SourceFieldSelectConfigApi | SourceFieldInputConfigApi

const SELECT_FIELD: SourceFieldSelectConfigApi = {
    type: 'select',
    name: 'response_types',
    label: 'Responses to sync',
    required: false,
    defaultValue: 'completed',
    options: [
        { label: 'Completed responses only', value: 'completed' },
        { label: 'All responses (including partial & started)', value: 'completed,partial,started' },
    ],
    caption: 'Changing this triggers a full refresh of the responses table.',
}

// The SSH host-key field is a textarea with a caption. The textarea branch used to drop the
// caption while every sibling rendered it, so a caption-carrying textarea renders no help.
const TEXTAREA_FIELD: SourceFieldInputConfigApi = {
    type: 'textarea',
    name: 'host_key',
    label: 'SSH host key (optional)',
    required: false,
    placeholder: '',
    secret: false,
    caption: 'Paste the server public host key to verify its identity on connect.',
}

const SOURCE_CONFIG = { name: 'Typeform', fields: [] } as unknown as SourceConfigResponseApi

const SWITCH_GROUP_FIELD: SourceFieldSwitchGroupConfigApi = {
    type: 'switch-group',
    name: 'custom_properties',
    label: 'Customize synced properties',
    default: false,
    fields: [
        {
            type: 'textarea',
            name: 'deals_properties',
            label: 'Deals properties',
            required: false,
            placeholder: '',
            secret: false,
        },
    ],
}

// Renders the switch group and reports the toggle's checked state alongside whether its child
// fields expanded — the bug was precisely those two disagreeing.
const switchGroupState = (storedGroupValue: any, formValue?: any): { checked: boolean; childrenVisible: boolean } => {
    const element = sourceFieldToElement(SWITCH_GROUP_FIELD, SOURCE_CONFIG, storedGroupValue)
    const rendered = element.props.children({ value: formValue, onChange: jest.fn() })
    const children = Array.isArray(rendered.props.children) ? rendered.props.children : [rendered.props.children]
    const toggle = children.find((child: any) => child && child.props && 'checked' in child.props)
    if (!toggle) {
        throw new Error('switch group rendered no toggle')
    }
    return { checked: toggle.props.checked, childrenVisible: !!children.find((child: any) => child?.props?.name) }
}

const CONNECTION_STRING_FIELD: SourceFieldInputConfigApi = {
    type: 'text',
    name: 'connection_string',
    label: 'Connection string (optional)',
    required: false,
    placeholder: 'postgresql://user:password@localhost:5432/database',
    secret: true,
}

const POSTGRES_CONFIG = { name: 'Postgres', fields: [] } as unknown as SourceConfigResponseApi

// Renders the connection string field at a given value and reports whether it tells the user the
// string didn't parse.
const connectionStringWarns = (value: string): boolean => {
    const element = sourceFieldToElement(CONNECTION_STRING_FIELD, POSTGRES_CONFIG)
    const lemonField = element.props.children.find((child: any) => child?.props?.name === 'connection_string')
    render(lemonField.props.children({ value, onChange: jest.fn() }))
    return screen.queryByText(/Couldn't read that connection string/) !== null
}

const HOST_FIELD: SourceFieldInputConfigApi = {
    type: 'text',
    name: 'host',
    label: 'Host',
    required: true,
    placeholder: '',
    secret: false,
}

const MYSQL_CONFIG = {
    name: 'MySQL',
    fields: [
        { type: 'text', name: 'host', label: 'Host', required: true, placeholder: '', secret: false },
        { type: 'ssh-tunnel', name: 'ssh_tunnel', label: 'Use SSH tunnel?' },
    ],
} as unknown as SourceConfigResponseApi

describe('SourceForm', () => {
    describe('sourceFieldToElement', () => {
        afterEach(cleanup)

        it.each([
            ['locked', { host: 'db.example.com' }, LOCKED_FIELD_REASON],
            ['not locked', { port: '5432' }, undefined],
        ])('renders a %s field read-only only when the locked values name it', (_name, locked, expectedReason) => {
            const element = sourceFieldToElement(
                HOST_FIELD,
                POSTGRES_CONFIG,
                undefined,
                false,
                undefined,
                undefined,
                locked
            )
            const input = element.props.children({ value: 'db.example.com', onChange: jest.fn() })
            expect(input.props.disabledReason).toEqual(expectedReason)
        })

        it('hides the connection string while values are locked, since parsing it overwrites them', () => {
            const element = sourceFieldToElement(
                CONNECTION_STRING_FIELD,
                POSTGRES_CONFIG,
                undefined,
                false,
                undefined,
                undefined,
                {
                    host: 'db.example.com',
                }
            )
            expect(element.props.children).toBeUndefined()
        })

        it.each([
            ['select', SELECT_FIELD],
            ['textarea', TEXTAREA_FIELD],
        ] as [string, CaptionField][])('renders a %s field caption as field help text', (_name, field) => {
            const element = sourceFieldToElement(field, SOURCE_CONFIG)
            expect(element.props.help).toBeTruthy()
        })

        it.each([
            ['select', SELECT_FIELD],
            ['textarea', TEXTAREA_FIELD],
        ] as [string, CaptionField][])('omits help when a %s field has no caption', (_name, field) => {
            const element = sourceFieldToElement({ ...field, caption: undefined }, SOURCE_CONFIG)
            expect(element.props.help).toBeUndefined()
        })

        // A string the parser rejects used to prefill nothing and say nothing, so the user only found
        // out at the next step, as required-field errors on Host, Port, Database, User and Password.
        it.each([
            ['stays quiet for a string it can read', 'postgresql://alice:s3cret@db.example.com:5432/analytics', false],
            ['warns when the database is missing', 'postgresql://alice:s3cret@db.example.com:5432', true],
            [
                'warns when the scheme belongs to another source',
                'mysql://alice:s3cret@db.example.com:3306/analytics',
                true,
            ],
            ['stays quiet while the value is still half typed', 'postgresq', false],
            ['stays quiet when the field is empty', '', false],
        ])('%s', (_name, value, expected) => {
            expect(connectionStringWarns(value)).toBe(expected)
        })

        // job_inputs cross an encrypted field that stringifies booleans, so the form prefills `enabled`
        // as "True"/"False". LemonSwitch checks `checked === true`, so an untranslated "True" rendered
        // the toggle off while the truthy string still expanded the children below it.
        it.each([
            ['prefilled as the string True', undefined, 'True', true],
            ['prefilled as the string False', undefined, 'False', false],
            ['toggled on in the form', undefined, true, true],
            ['stored as the string True before the prefill lands', { enabled: 'True' }, undefined, true],
            ['never configured', undefined, undefined, false],
            ['toggled off in the form over a stored True', { enabled: 'True' }, false, false],
        ])('reflects a switch group %s', (_name, storedGroupValue, formValue, expected) => {
            expect(switchGroupState(storedGroupValue, formValue)).toEqual({
                checked: expected,
                childrenVisible: expected,
            })
        })
    })

    describe('SourceFormComponent', () => {
        beforeEach(() => {
            initKeaTests()
        })

        afterEach(() => {
            cleanup()
            jest.restoreAllMocks()
        })

        // A database in a private subnet is reachable only through an SSH tunnel, and the direct-query
        // adapters open one, so every access mode offers the tunnel.
        it.each([
            ['creating a direct source', 'direct', false],
            ['editing a direct source', 'direct', true],
            ['creating a synced source', 'warehouse', false],
        ] as const)('shows the SSH tunnel option when %s', async (_name, accessMethod, isUpdate) => {
            const availableSources = { MySQL: MYSQL_CONFIG }
            jest.spyOn(api.externalDataSources, 'wizard').mockResolvedValue(availableSources)

            render(
                <Provider>
                    <SourceFormContainer
                        sourceConfig={MYSQL_CONFIG}
                        initialAccessMethod={accessMethod}
                        sourceWizardLogicProps={{ availableSources }}
                        setSourceConfigValue={isUpdate ? jest.fn() : undefined}
                    />
                </Provider>
            )

            expect(await screen.findByText('Host')).toBeInTheDocument()
            expect(screen.getByText('Use SSH tunnel?')).toBeInTheDocument()
        })
    })
})
