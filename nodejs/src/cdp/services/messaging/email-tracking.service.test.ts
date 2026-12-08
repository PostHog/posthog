import '~/tests/helpers/mocks/consumer.mock'
import { createMockJobQueue } from '~/tests/helpers/mocks/job-queue.mock'
import { mockProducerObserver } from '~/tests/helpers/mocks/producer.mock'
import { mockFetch, mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { readFileSync } from 'fs'
import { Server } from 'http'
import { Message } from 'node-rdkafka'
import { join } from 'path'
import { Pool } from 'pg'
import { register } from 'prom-client'
import supertest from 'supertest'
import express from 'ultimate-express'
import { v5 as uuidv5 } from 'uuid'

import { FixtureHogFlowBuilder } from '~/cdp/_tests/builders/hogflow.builder'
import { sesTransportFor } from '~/cdp/_tests/email-delivery-fakes'
import { startFakeSes } from '~/cdp/_tests/fake-ses'
import {
    createExampleInvocation,
    createKafkaMessage,
    insertHogFunction,
    insertIntegration,
} from '~/cdp/_tests/fixtures'
import { hideHogFlowsFromReplica, insertHogFlow } from '~/cdp/_tests/fixtures-hogflows'
import { CdpApi } from '~/cdp/cdp-api'
import { createCdpCoreServices } from '~/cdp/cdp-services'
import { CdpSesWebhooksConsumer } from '~/cdp/consumers/cdp-ses-webhooks.consumer'
import { CyclotronJobInvocationHogFunction, HogFunctionType } from '~/cdp/types'
import { setupExpressApp } from '~/common/api/router'
import { defaultConfig } from '~/common/config/config'
import {
    KAFKA_APP_METRICS_2,
    KAFKA_CDP_SES_WEBHOOKS,
    KAFKA_EMAIL_STATUS,
    KAFKA_LOG_ENTRIES,
} from '~/common/config/kafka-topics'
import { StallingValkeyProxy } from '~/common/redis/_tests/stalling-valkey-proxy'
import { createRedisV2PoolFromConfig } from '~/common/redis/redis-v2'
import { closeHub, createHub } from '~/common/utils/db/hub'
import { PostgresUse } from '~/common/utils/db/postgres'
import * as envUtils from '~/common/utils/env-utils'
import { UUIDT } from '~/common/utils/utils'
import { createCdpConsumerDeps } from '~/tests/helpers/cdp'
import { waitForExpect } from '~/tests/helpers/expectations'
import { sentInternalEvent } from '~/tests/helpers/internal-capture'
import { pinDate } from '~/tests/helpers/pin-date'
import { createTestTeamFixture } from '~/tests/helpers/sql'

import { Hub, Team } from '../../../types'
import { TRANSACTIONAL_EMAIL_EVENT } from '../hogflows/hogflow-sensitivity'
import { TeamWorkflowsConfigService } from '../managers/team-workflows-config.service'
import { EmailSuppressionService } from './email-suppression.service'
import {
    EmailTrackingService,
    METRIC_NAME_TO_EVENT_NAME,
    PIXEL_GIF,
    UNSIGNED_REDIRECT_SUNSET,
    addTrackingToEmail,
    decodeHtmlEntitiesInHref,
    resolveEmailEngagementDistinctId,
} from './email-tracking.service'
import { SES_EMAIL_STATUS_TAG, SesWebhookHandler } from './helpers/ses'
import { SnsEnvelope } from './helpers/sns-envelope'
import {
    EmailTrackingCodeSigner,
    MESSAGE_CREATED_HEADER_NAME,
    TRACKING_CODE_HEADER_NAME,
} from './helpers/tracking-code'
import { MessageDelivery } from './message-delivery'

describe('EmailTrackingService', () => {
    let hub: Hub
    let team: Team

    const signer = new EmailTrackingCodeSigner(defaultConfig.ENCRYPTION_SALT_KEYS, defaultConfig.CDP_EMAIL_TRACKING_URL)

    const queuedSesNotifications = (): Message[] =>
        mockProducerObserver
            .getProducedKafkaMessagesForTopic(KAFKA_CDP_SES_WEBHOOKS)
            .map(({ key, value }) => createKafkaMessage(value, { key: key ?? undefined }))

    beforeEach(async () => {
        hub = await createHub({})
        team = (await createTestTeamFixture(hub.postgres)).team

        mockFetch.mockClear()
        mockInternalFetch.mockClear()
        mockProducerObserver.resetKafkaProducer()
    })

    afterEach(async () => {
        await closeHub(hub)
    })

    describe('addTrackingToEmail', () => {
        const invocation = {
            functionId: 'fn-1',
            id: 'inv-1',
            teamId: 1,
            state: {},
        } as any

        const extractTarget = (html: string): string => {
            const match = html.match(/href="[^"]*target=([^"&]+)/)
            if (!match) {
                throw new Error(`no tracking href in: ${html}`)
            }
            return decodeURIComponent(match[1])
        }

        it.each([
            [
                'named entity &amp;',
                '<body><a href="https://example.com/?foo=bar&amp;baz=bop">x</a></body>',
                'https://example.com/?foo=bar&baz=bop',
            ],
            [
                'decimal numeric entity &#38;',
                '<body><a href="https://example.com/?a=1&#38;b=2">x</a></body>',
                'https://example.com/?a=1&b=2',
            ],
            [
                'hex numeric entity &#x26;',
                '<body><a href="https://example.com/?a=1&#x26;b=2">x</a></body>',
                'https://example.com/?a=1&b=2',
            ],
            [
                'uppercase named entity &AMP;',
                '<body><a href="https://example.com/?a=1&AMP;b=2">x</a></body>',
                'https://example.com/?a=1&b=2',
            ],
            [
                'plain URL with no entities',
                '<body><a href="https://example.com/path">x</a></body>',
                'https://example.com/path',
            ],
        ])('decodes %s in the redirect target', (_name, html, expected) => {
            expect(extractTarget(addTrackingToEmail(html, invocation, signer))).toBe(expected)
        })

        // The pixel and redirect URLs are the only tracking carrier for a provider whose opens and
        // clicks we record ourselves, so a version missing here means those engagement metrics never
        // split by version however the send path is configured.
        it('carries the sending version into the pixel and redirect codes', () => {
            const flowInvocation = { ...invocation, state: { ...invocation.state, renderedWorkflowVersion: 7 } }
            const html = '<body><a href="https://example.com/">x</a></body>'

            const out = addTrackingToEmail(html, flowInvocation, signer)
            const codes = [...out.matchAll(/ph_id=([A-Za-z0-9_.-]+)/g)].map((match) => match[1])

            expect(codes).toHaveLength(2) // one redirect, one pixel
            for (const code of codes) {
                expect(signer.parse(code)?.workflowVersion).toBe(7)
            }
        })

        it('mints no version for a hog function send, which has no workflow', () => {
            const out = addTrackingToEmail('<body><a href="https://example.com/">x</a></body>', invocation, signer)
            const code = out.match(/ph_id=([A-Za-z0-9_.-]+)/)![1]

            expect(signer.parse(code)?.workflowVersion).toBeUndefined()
        })

        it.each([
            ['written out', 'javascript:alert(1)'],
            ['entity-encoded', 'java&#x73;cript:alert(1)'],
            ['split by a tab reference', 'java&#X09;script:alert(1)'],
            ['split by a newline reference', 'jav&#10;ascript:alert(1)'],
            ['split by a raw carriage return', 'java\rscript:alert(1)'],
            ['led by a control character', '&#x01;javascript:alert(1)'],
        ])('skips a javascript: href that is %s', (_, href) => {
            const out = addTrackingToEmail(`<body><a href="${href}">x</a></body>`, invocation, signer)
            expect(out).toContain(`href="${href}"`)
            expect(out).not.toContain('target=')
        })

        const sensitiveInvocation = {
            ...invocation,
            hogFunction: { metadata: { sensitive: true, template_uuid: 'template-1' } },
        }
        const clickDisabledInvocation = {
            ...invocation,
            hogFunction: { metadata: { sensitive: false, template_uuid: 'template-1', click_tracking_enabled: false } },
        }

        it.each([
            ['clicktracking="off"', '<body><a href="https://example.com" clicktracking="off">x</a></body>', invocation],
            ['data-ph-no-track', '<body><a href="https://example.com" data-ph-no-track>x</a></body>', invocation],
            ['a sensitive template', '<body><a href="https://example.com">x</a></body>', sensitiveInvocation],
            [
                'a template with click tracking disabled',
                '<body><a href="https://example.com">x</a></body>',
                clickDisabledInvocation,
            ],
            [
                'clicktracking="off" after a quoted >',
                '<body><a href="https://example.com" title="1 > 0" clicktracking="off">x</a></body>',
                invocation,
            ],
        ])('leaves the anchor untouched when it opts out via %s', (_name, html, inv) => {
            const out = addTrackingToEmail(html, inv, signer)
            expect(out).toContain(html.slice('<body>'.length, -'</body>'.length))
        })

        it('still wraps the link when the opt-out marker is on a child, not the anchor tag', () => {
            const html = '<body><a href="https://example.com"><span data-ph-no-track>x</span></a></body>'
            const out = addTrackingToEmail(html, invocation, signer)
            expect(out).toContain('target=')
        })

        describe('ses mode', () => {
            const sesTrack = (html: string): string => addTrackingToEmail(html, invocation, signer, false, 'ses')

            it('leaves hrefs pointing at the destination and tags each anchor by position', () => {
                const out = sesTrack(
                    '<body><a href="https://example.com/a">a</a><a href="https://example.com/b">b</a></body>'
                )
                // A wrapper here would bury the destination inside a per-send URL that SES then
                // reports verbatim as click.link, which is what makes per-link counts impossible.
                expect(out).not.toContain('/public/m/redirect')
                expect(out).toContain('<a href="https://example.com/a" ses:tags="phl:0">')
                expect(out).toContain('<a href="https://example.com/b" ses:tags="phl:1">')
            })

            it.each([
                [
                    'a single-quoted href',
                    `<a href='https://example.com/a'>a</a>`,
                    `<a href='https://example.com/a' ses:tags="phl:0">a</a>`,
                ],
                [
                    'an unquoted href',
                    '<a href=https://example.com/a>a</a>',
                    '<a href=https://example.com/a ses:tags="phl:0">a</a>',
                ],
                [
                    'spaces around the equals sign',
                    '<a href = "https://example.com/a">a</a>',
                    '<a href = "https://example.com/a" ses:tags="phl:0">a</a>',
                ],
                [
                    'an uppercase tag',
                    '<A HREF="https://example.com/a">a</A>',
                    '<A HREF="https://example.com/a" ses:tags="phl:0">a</A>',
                ],
                [
                    'a self-closing opening tag',
                    '<a href="https://example.com/a" />a</a>',
                    '<a href="https://example.com/a" ses:tags="phl:0">a</a>',
                ],
                [
                    'a stray opener inside the tag',
                    '<a <a href="https://example.com/a">a</a>',
                    '<a <a href="https://example.com/a" ses:tags="phl:0">a</a>',
                ],
                [
                    'an unclosed anchor before a closed one',
                    '<a href="https://example.com/a">a<a href="https://example.com/b">b</a>',
                    '<a href="https://example.com/a" ses:tags="phl:0">a<a href="https://example.com/b" ses:tags="phl:1">b</a>',
                ],
                [
                    'a named anchor after a link',
                    '<a href="https://example.com/a">a</a><a name="top">b</a>',
                    '<a href="https://example.com/a" ses:tags="phl:0">a</a><a name="top">b</a>',
                ],
                [
                    'a named anchor before a link',
                    '<a name="top">a<a href="https://example.com/b">b</a>',
                    '<a name="top">a<a href="https://example.com/b" ses:tags="phl:0">b</a>',
                ],
                [
                    'an unquoted ses:tags value holding a double quote',
                    '<a href="https://example.com/a" ses:tags=campaign:blue"suffix>a</a>',
                    '<a href="https://example.com/a" ses:tags="campaign:blue&quot;suffix;phl:0">a</a>',
                ],
                [
                    'a self-closed SVG link before an SVG shape',
                    '<svg><a href="https://example.com/a"/><rect width="100" height="100"/></svg>',
                    '<svg><a href="https://example.com/a"/><rect width="100" height="100"/></svg>',
                ],
                [
                    'an anchor that never closes',
                    '<a href="https://example.com/a">a',
                    '<a href="https://example.com/a" ses:tags="phl:0">a',
                ],
                [
                    'a quoted > in the href',
                    '<a href="https://example.com/?q=1>0">a</a>',
                    '<a href="https://example.com/?q=1>0" ses:tags="phl:0">a</a>',
                ],
                [
                    'a single-quoted href holding a >',
                    `<a href='https://example.com/?q=1>0'>a</a>`,
                    `<a href='https://example.com/?q=1>0' ses:tags="phl:0">a</a>`,
                ],
                [
                    'an unquoted href holding an apostrophe, before text holding another',
                    "<a href=https://example.com/it's>Bob's</a>",
                    '<a href=https://example.com/it\'s ses:tags="phl:0">Bob\'s</a>',
                ],
                [
                    "an unquoted href holding =' and a >",
                    "<a href=https://example.com/?q='a>Bob's</a>",
                    '<a href=https://example.com/?q=\'a ses:tags="phl:0">Bob\'s</a>',
                ],
                [
                    'a quote that never closes, before a quoted >',
                    `<a href="https://example.com" title="Note ='one>Bob's</a>`,
                    `<a href="https://example.com" title="Note ='one ses:tags="phl:0">Bob's</a>`,
                ],
                [
                    'a quote that never closes, before a named quoted >',
                    `<a href="https://example.com" title="Note setting='one>Bob's</a>`,
                    `<a href="https://example.com" title="Note setting='one ses:tags="phl:0">Bob's</a>`,
                ],
                [
                    'a non-breaking space inside an unquoted value, before a quote',
                    `<a href="https://example.com" title=a\u00a0b='c>Bob's</a>`,
                    `<a href="https://example.com" title=a\u00a0b='c ses:tags="phl:0">Bob's</a>`,
                ],
                [
                    'ses:tags quoted in a title before the href',
                    `<a title="a > ses:tags='x'" href="https://example.com/a">a</a>`,
                    `<a title="a > ses:tags='x'" href="https://example.com/a" ses:tags="phl:0">a</a>`,
                ],
                [
                    'an uppercase Outlook conditional',
                    '<!--[IF mso]><a href="https://example.com/a">a</a><![endif]-->',
                    '<!--[IF mso]><a href="https://example.com/a" ses:tags="phl:0">a</a><![endif]-->',
                ],
                [
                    'a comment that only starts like an Outlook conditional',
                    '<!--[if this link is old <a href="https://example.com/old">old</a> --><a href="https://example.com/b">b</a>',
                    '<!--[if this link is old <a href="https://example.com/old">old</a> --><a href="https://example.com/b" ses:tags="phl:0">b</a>',
                ],
                [
                    'a tag that only starts with a',
                    '<abbr href="https://example.com/a">a</abbr><a href="https://example.com/b">b</a>',
                    '<abbr href="https://example.com/a">a</abbr><a href="https://example.com/b" ses:tags="phl:0">b</a>',
                ],
            ])('tags the anchors in %s', (_name, body, tagged) => {
                expect(sesTrack(`<body>${body}</body>`)).toBe(`<body>${tagged}</body>`)
            })

            it.each([
                [
                    'clicktracking="off"',
                    '<a href="https://example.com" clicktracking="off">x</a>',
                    invocation,
                    '<a href="https://example.com" clicktracking="off" ses:no-track>x</a>',
                ],
                [
                    'data-ph-no-track',
                    '<a href="https://example.com" data-ph-no-track>x</a>',
                    invocation,
                    '<a href="https://example.com" data-ph-no-track ses:no-track>x</a>',
                ],
                [
                    'a sensitive template',
                    '<a href="https://example.com">x</a>',
                    sensitiveInvocation,
                    '<a href="https://example.com" ses:no-track>x</a>',
                ],
                [
                    'a template with click tracking disabled',
                    '<a href="https://example.com">x</a>',
                    clickDisabledInvocation,
                    '<a href="https://example.com" ses:no-track>x</a>',
                ],
                [
                    'a sensitive template with an unquoted trailing-slash href',
                    '<a ses:tags="campaign:reset" href=https://example.com/reset/token/>x</a>',
                    sensitiveInvocation,
                    '<a ses:tags="campaign:reset" href=https://example.com/reset/token/ ses:no-track>x</a>',
                ],
                [
                    'clicktracking="off" after a quoted >',
                    '<a href="https://example.com/?q=1>0" clicktracking="off">x</a>',
                    invocation,
                    '<a href="https://example.com/?q=1>0" clicktracking="off" ses:no-track>x</a>',
                ],
                [
                    'data-ph-no-track after a non-breaking space value and a quoted >',
                    '<a href="https://example.com" title=  aria-label="1 > 0" data-ph-no-track>x</a>',
                    invocation,
                    '<a href="https://example.com" title=  aria-label="1 > 0" data-ph-no-track ses:no-track>x</a>',
                ],
                [
                    'a sensitive template whose link closes with a space',
                    '<a href="https://example.com/reset">x</a >',
                    sensitiveInvocation,
                    '<a href="https://example.com/reset" ses:no-track>x</a >',
                ],
                [
                    'a sensitive template whose link closes in uppercase across a line break',
                    '<a href="https://example.com/reset">x</A\n>',
                    sensitiveInvocation,
                    '<a href="https://example.com/reset" ses:no-track>x</A\n>',
                ],
                [
                    'a sensitive template whose link closes with a slash',
                    '<a href="https://example.com/reset">x</a/>',
                    sensitiveInvocation,
                    '<a href="https://example.com/reset" ses:no-track>x</a/>',
                ],
                [
                    'a sensitive template whose link holds a comment with a spaced end tag',
                    `<a href="https://example.com/first">First<!-- </a > <a href="sample --></a><a href='https://example.com/second'><span title="Second">Second</span></a>`,
                    sensitiveInvocation,
                    `<a href="https://example.com/first" ses:no-track>First<!-- </a > <a href="sample --></a><a href='https://example.com/second' ses:no-track><span title="Second">Second</span></a>`,
                ],
                [
                    'a sensitive template whose link holds a comment with a plain end tag',
                    `<a href="https://example.com/first">First<!-- </a> <a href="sample --></a><a href='https://example.com/second'><span title="Second">Second</span></a>`,
                    sensitiveInvocation,
                    `<a href="https://example.com/first" ses:no-track>First<!-- </a> <a href="sample --></a><a href='https://example.com/second' ses:no-track><span title="Second">Second</span></a>`,
                ],
                [
                    'a sensitive template with a commented-out link opener before a link',
                    '<!-- <a href="https://example.com/old"> --><a href="https://example.com/reset">x</a>',
                    sensitiveInvocation,
                    '<!-- <a href="https://example.com/old"> --><a href="https://example.com/reset" ses:no-track>x</a>',
                ],
                [
                    'a sensitive template with a link inside an Outlook conditional comment',
                    '<!--[if mso]><a href="https://example.com/reset">x</a><![endif]-->',
                    sensitiveInvocation,
                    '<!--[if mso]><a href="https://example.com/reset" ses:no-track>x</a><![endif]-->',
                ],
                [
                    'a sensitive template with a link inside an Outlook downlevel-revealed comment',
                    '<!--[if !mso]><!--><a href="https://example.com/reset">x</a><!--<![endif]-->',
                    sensitiveInvocation,
                    '<!--[if !mso]><!--><a href="https://example.com/reset" ses:no-track>x</a><!--<![endif]-->',
                ],
                [
                    'a sensitive template whose link has a quoted > before its href',
                    '<a title="a > b" href="https://example.com/reset">x</a>',
                    sensitiveInvocation,
                    '<a title="a > b" href="https://example.com/reset" ses:no-track>x</a>',
                ],
                [
                    'a sensitive template with a quoted <!-- before a link and a comment',
                    '<span title="<!--">x</span><a href="https://example.com/reset">x</a><!-- footer -->',
                    sensitiveInvocation,
                    '<span title="<!--">x</span><a href="https://example.com/reset" ses:no-track>x</a><!-- footer -->',
                ],
                [
                    'a sensitive template whose comment opens with <!--!> and holds a style tag',
                    '<!--!><style>--><a href="https://example.com/reset">x</a><style></style>',
                    sensitiveInvocation,
                    '<!--!><style>--><a href="https://example.com/reset" ses:no-track>x</a><style></style>',
                ],
                [
                    'a sensitive template with an empty comment before a link',
                    '<!--><!---><a href="https://example.com/reset">x</a>',
                    sensitiveInvocation,
                    '<!--><!---><a href="https://example.com/reset" ses:no-track>x</a>',
                ],
                [
                    'a sensitive template whose doctype quotes a style tag',
                    '<!DOCTYPE html SYSTEM "<style>"><a href="https://example.com/reset">x</a><style></style>',
                    sensitiveInvocation,
                    '<!DOCTYPE html SYSTEM "<style>"><a href="https://example.com/reset" ses:no-track>x</a><style></style>',
                ],
                [
                    'a sensitive template with a CDATA section holding a style tag outside SVG',
                    '<![CDATA[<style>]]><a href="https://example.com/reset">x</a><style></style>',
                    sensitiveInvocation,
                    '<![CDATA[<style>]]><a href="https://example.com/reset" ses:no-track>x</a><style></style>',
                ],
                [
                    'a sensitive template with a processing instruction holding a quote',
                    '<?php echo "<b title="; ?><a href="https://example.com/reset">x</a>',
                    sensitiveInvocation,
                    '<?php echo "<b title="; ?><a href="https://example.com/reset" ses:no-track>x</a>',
                ],
                [
                    'a sensitive template whose link names ses:no-track with a Kelvin sign',
                    '<a href="https://example.com/reset" ses:no-tracK>x</a>',
                    sensitiveInvocation,
                    '<a href="https://example.com/reset" ses:no-tracK ses:no-track>x</a>',
                ],
                [
                    'a sensitive template whose link title quotes a spaced end tag',
                    '<a href="https://example.com/reset" title="Example > </a >">x</a>',
                    sensitiveInvocation,
                    '<a href="https://example.com/reset" title="Example > </a >" ses:no-track>x</a>',
                ],
                [
                    'a sensitive template whose link holds a child title quoting a link',
                    `<a href="https://example.com/reset"><span title="</a ><a href='https://example.com/x'>">x</span></a>`,
                    sensitiveInvocation,
                    `<a href="https://example.com/reset" ses:no-track><span title="</a ><a href='https://example.com/x'>">x</span></a>`,
                ],
                [
                    'a sensitive template with tag-like text in a style block',
                    `<style>a::after { content: '<span title="'; }</style><a href="https://example.com/reset">x</a>`,
                    sensitiveInvocation,
                    `<style>a::after { content: '<span title="'; }</style><a href="https://example.com/reset" ses:no-track>x</a>`,
                ],
                [
                    'a sensitive template whose link holds a quoted end tag before a second link',
                    '<a href="https://example.com/a"><span title="</a>">a</span><a href="https://example.com/reset">b</a>',
                    sensitiveInvocation,
                    '<a href="https://example.com/a" ses:no-track><span title="</a>">a</span><a href="https://example.com/reset" ses:no-track>b</a>',
                ],
                [
                    'a sensitive template whose last link never closes after a quoted end tag',
                    '<a href="https://example.com/reset">Reset<span title="</a>"> now</span>',
                    sensitiveInvocation,
                    '<a href="https://example.com/reset" ses:no-track>Reset<span title="</a>"> now</span>',
                ],
                [
                    'a sensitive template with a link between self-closed and closed SVG titles',
                    '<svg><title/></svg><a href="https://example.com/reset">x</a><svg><title>Logo</title></svg>',
                    sensitiveInvocation,
                    '<svg><title/></svg><a href="https://example.com/reset" ses:no-track>x</a><svg><title>Logo</title></svg>',
                ],
                [
                    'a sensitive template whose style ends in an unquoted value with a slash',
                    `<style id=theme/>a::after { content: "<span title='"; }</style><a title="1 > 0" href="https://example.com/reset">x</a>`,
                    sensitiveInvocation,
                    `<style id=theme/>a::after { content: "<span title='"; }</style><a title="1 > 0" href="https://example.com/reset" ses:no-track>x</a>`,
                ],
                [
                    'a sensitive template with a literal style tag in xmp text before a link',
                    '<xmp><style></xmp><a href="https://example.com/reset">x</a><style>a { color: red; }</style>',
                    sensitiveInvocation,
                    '<xmp><style></xmp><a href="https://example.com/reset" ses:no-track>x</a><style>a { color: red; }</style>',
                ],
                [
                    'a sensitive template with a literal style tag in SVG CDATA before a link',
                    '<svg><![CDATA[<style>]]></svg><a href="https://example.com/reset">x</a><style>a { color: red; }</style>',
                    sensitiveInvocation,
                    '<svg><![CDATA[<style>]]></svg><a href="https://example.com/reset" ses:no-track>x</a><style>a { color: red; }</style>',
                ],
                [
                    'a sensitive template whose link names ses:no-track only in a title',
                    '<a title="ses:no-track" href="https://example.com/reset">x</a>',
                    sensitiveInvocation,
                    '<a title="ses:no-track" href="https://example.com/reset" ses:no-track>x</a>',
                ],
                [
                    'a sensitive template whose link already carries ses:no-track',
                    '<a SES:NO-TRACK href="https://example.com/reset">x</a>',
                    sensitiveInvocation,
                    '<a SES:NO-TRACK href="https://example.com/reset">x</a>',
                ],
            ])('translates the %s opt-out into ses:no-track', (_name, anchor, inv, translated) => {
                // SES honors only its own attribute, so without this the anchor is still rewritten
                // to awstrack.me and app deeplinks stop resolving.
                const out = addTrackingToEmail(`<body>${anchor}</body>`, inv, signer, false, 'ses')
                expect(out).toBe(`<body>${translated}</body>`)
            })

            it('merges into an author-supplied ses:tags value instead of emitting a second attribute', () => {
                const out = sesTrack('<body><a href="https://example.com" ses:tags="campaign:spring">x</a></body>')
                expect(out).toContain('ses:tags="campaign:spring;phl:0"')
            })

            it('keeps anchor positions stable when an earlier link opts out', () => {
                const out = sesTrack(
                    '<body><a href="https://example.com/a" data-ph-no-track>a</a><a href="https://example.com/b">b</a></body>'
                )
                expect(out).toContain('ses:tags="phl:1"')
            })
        })

        const invocationWithDistinctId = {
            functionId: 'fn-1',
            id: 'inv-1',
            teamId: 1,
            state: { globals: { event: { distinct_id: 'leaky-id' } } },
        } as any
        const phIdOf = (html: string): string => html.match(/ph_id=([A-Za-z0-9._-]+)/)![1]

        it('omits distinct_id from the public tracking URLs in production (Referer-leak guard)', () => {
            const devSpy = jest.spyOn(envUtils, 'isDevEnv').mockReturnValue(false)
            const testSpy = jest.spyOn(envUtils, 'isTestEnv').mockReturnValue(false)
            try {
                const out = addTrackingToEmail(
                    '<body><a href="https://example.com">x</a></body>',
                    invocationWithDistinctId,
                    signer
                )
                expect(signer.parse(phIdOf(out))?.distinctId).toBeUndefined()
            } finally {
                devSpy.mockRestore()
                testSpy.mockRestore()
            }
        })
    })

    describe('decodeHtmlEntitiesInHref', () => {
        it.each([
            ['https://example.com/?a=1&amp;b=2', 'https://example.com/?a=1&b=2'],
            ['https://example.com/?a=1&#38;b=2', 'https://example.com/?a=1&b=2'],
            ['https://example.com/?a=1&#x26;b=2', 'https://example.com/?a=1&b=2'],
            ['https://example.com/?a=1&amp;b=2&amp;c=3', 'https://example.com/?a=1&b=2&c=3'],
            ['https://example.com/?a=1&AMP;b=2&#X26;c=3', 'https://example.com/?a=1&b=2&c=3'],
            ['https://example.com/?a=1&Amp;b=2&APOS;c=3', 'https://example.com/?a=1&Amp;b=2&APOS;c=3'],
            [
                'https://example.com/?q=&#xD800;&#XDFFF;&#55296;&#x1F600;',
                'https://example.com/?q=\uFFFD\uFFFD\uFFFD\u{1F600}',
            ],
            ['https://example.com/path', 'https://example.com/path'],
            // Non-entity ampersands (legacy unencoded HTML) pass through untouched.
            ['https://example.com/?a=1&b=2', 'https://example.com/?a=1&b=2'],
            // Out-of-range code points (> 0x10FFFF) must not throw RangeError;
            // the entity is left as-is.
            ['https://example.com/?x=&#x200000;', 'https://example.com/?x=&#x200000;'],
            ['https://example.com/?x=&#2097152;', 'https://example.com/?x=&#2097152;'],
        ])('decodes %s to %s', (input, expected) => {
            expect(decodeHtmlEntitiesInHref(input)).toBe(expected)
        })
    })

    describe('api', () => {
        let api: CdpApi
        let app: express.Application
        let hogFunction: HogFunctionType
        const invocationId = 'invocation-id'
        let server: Server

        beforeEach(async () => {
            api = new CdpApi(hub, createCdpConsumerDeps(hub), {
                hogQueue: createMockJobQueue(),
                hogflowQueue: createMockJobQueue(),
            })
            app = setupExpressApp()
            app.use('/', api.router())
            server = app.listen(0, () => {})

            hogFunction = await insertHogFunction(hub.postgres, team.id)
        })

        afterEach(() => {
            server.close()
        })

        // In production, opens/clicks come from SES webhooks. In dev/test (which jest runs as)
        // there is no SES, so the pixel/redirect handlers themselves emit the metric — these
        // tests run in test env and exercise that path.
        describe('handleEmailTrackingRedirect', () => {
            const trackingCode = (): string =>
                signer.generate({ functionId: hogFunction.id, id: invocationId, teamId: team.id })

            const mintedLinkPath = (target: string): string => {
                const link = new URL(
                    signer.redirectUrl({ functionId: hogFunction.id, id: invocationId, teamId: team.id }, target)
                )
                return `${link.pathname}${link.search}`
            }

            const realNow = Date.now
            let clock: jest.SpyInstance
            // Shifts the clock instead of freezing it, because waitForExpect reads Date.now for its timeout.
            const setClock = (at: number): void => {
                const offset = at - realNow()
                clock.mockImplementation(() => realNow() + offset)
            }

            beforeEach(() => {
                clock = jest.spyOn(Date, 'now')
                setClock(UNSIGNED_REDIRECT_SUNSET - 60_000)
            })

            afterEach(() => {
                clock.mockRestore()
            })

            const expectLinkClickedMetrics = async (count: number): Promise<void> => {
                await waitForExpect(() => {
                    const messages = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    expect(messages).toHaveLength(count)
                    for (const message of messages) {
                        expect(message.value).toMatchObject({
                            team_id: team.id,
                            metric_name: 'email_link_clicked',
                            metric_kind: 'email',
                        })
                    }
                })
            }

            it('should redirect a signed link after the unsigned link sunset and record an email_link_clicked metric', async () => {
                setClock(UNSIGNED_REDIRECT_SUNSET)
                const res = await supertest(app).get(mintedLinkPath('https://example.com/?a=1&b=2'))
                expect(res.status).toBe(302)
                expect(res.headers.location).toBe('https://example.com/?a=1&b=2')

                await expectLinkClickedMetrics(1)
            })

            it.each([
                [
                    'two valid hrefs',
                    `<a href="https://example.com/a" href='https://example.com/b'>x</a>`,
                    'https://example.com/b',
                ],
                [
                    'a javascript: href after a valid one',
                    '<a href="https://example.com/a" href="javascript:x">x</a>',
                    'https://example.com/a',
                ],
                ['a quoted href holding a >', '<a href="https://example.com/?a>b">x</a>', 'https://example.com/?a%3Eb'],
                [
                    'an empty unquoted href after a valid one',
                    '<a href="https://example.com/a" href=>x</a>',
                    'https://example.com/a',
                ],
                [
                    'a title quoting an href after a >',
                    `<a href="https://example.com/a" title="x > href='https://example.org/'">x</a>`,
                    'https://example.com/a',
                ],
            ])('should redirect a tracked link in %s to its last trackable href', async (_name, anchor, expected) => {
                const html = addTrackingToEmail(
                    `<body>${anchor}</body>`,
                    { functionId: hogFunction.id, id: invocationId, teamId: team.id, state: {} } as any,
                    signer
                )
                const link = new URL(html.match(/href="([^"]+\/public\/m\/redirect[^"]+)"/)![1])

                const res = await supertest(app).get(`${link.pathname}${link.search}`)

                expect(res.status).toBe(302)
                expect(res.headers.location).toBe(expected)
            })

            it('should leave a bare href ahead of the rewritten one, as browsers read the first', () => {
                const html = addTrackingToEmail(
                    '<body><a href href="https://example.com/a">x</a></body>',
                    { functionId: hogFunction.id, id: invocationId, teamId: team.id, state: {} } as any,
                    signer
                )
                expect(html).toMatch(/^<body><a href href="[^"]+\/public\/m\/redirect[^"]+">x<\/a>/)
            })

            it('should redirect tracked links on a sensitive template that opts in while leaving opted-out links direct', async () => {
                const html = addTrackingToEmail(
                    '<body><a href="https://example.com/a">a</a><a href="https://example.com/b" data-ph-no-track>b</a></body>',
                    {
                        functionId: hogFunction.id,
                        id: invocationId,
                        teamId: team.id,
                        state: {},
                        hogFunction: {
                            metadata: { sensitive: true, template_uuid: 'template-1', click_tracking_enabled: true },
                        },
                    } as any,
                    signer
                )
                const link = new URL(html.match(/href="([^"]+\/public\/m\/redirect[^"]+)"/)![1].replace(/&amp;/g, '&'))

                const res = await supertest(app).get(`${link.pathname}${link.search}`)

                expect(res.status).toBe(302)
                expect(res.headers.location).toBe('https://example.com/a')
                expect(html).toContain('<a href="https://example.com/b" data-ph-no-track>b</a>')
                await expectLinkClickedMetrics(1)
            })

            it.each([
                [
                    'has no tracking code',
                    () => '/public/m/redirect?target=https://other.example/',
                    'https://other.example/',
                    0,
                ],
                [
                    'has no target signature',
                    () => `/public/m/redirect?ph_id=${trackingCode()}&target=https://other.example/`,
                    'https://other.example/',
                    1,
                ],
                [
                    'has its target swapped after signing',
                    () =>
                        mintedLinkPath('https://example.com/').replace(/target=[^&]+/, 'target=https://other.example/'),
                    'https://other.example/',
                    1,
                ],
                [
                    'carries markup in its target',
                    // The URL parser percent-encodes markup in a query or a hierarchical path, but keeps it raw in
                    // the opaque path of a mailto: URL, so only this target depends on the page escaping it.
                    () =>
                        `/public/m/redirect?target=${encodeURIComponent('mailto:"><script>alert(1)</script>@example.com')}`,
                    'mailto:&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;@example.com',
                    0,
                ],
                [
                    'points at an email address',
                    () => '/public/m/redirect?target=mailto:someone@example.com',
                    'mailto:someone@example.com',
                    0,
                ],
            ])(
                'should show a confirmation page instead of redirecting when the link %s',
                async (_name, path, expectedHref, expectedMetrics) => {
                    const res = await supertest(app).get(path())
                    expect(res.status).toBe(200)
                    expect(res.headers.location).toBeUndefined()
                    expect(res.headers).toMatchObject({
                        'content-type': 'text/html; charset=utf-8',
                        'x-content-type-options': 'nosniff',
                        'cache-control': 'no-store',
                    })
                    expect(res.headers['content-security-policy']).toContain("default-src 'none'")
                    expect(res.text).toContain(`href="${expectedHref}"`)
                    expect(res.text).not.toContain('<script')

                    await expectLinkClickedMetrics(expectedMetrics)
                }
            )

            it('should return 404 for an unsigned link after the unsigned link sunset', async () => {
                setClock(UNSIGNED_REDIRECT_SUNSET)
                const res = await supertest(app).get('/public/m/redirect?target=https://other.example/')
                expect(res.status).toBe(404)
            })

            it.each([
                ['the target is not provided', () => `/public/m/redirect?ph_id=${trackingCode()}`],
                ['an unsigned target has a script scheme', () => '/public/m/redirect?target=javascript:alert(1)'],
                ['an unsigned target opens an app', () => '/public/m/redirect?target=sms:5555550100'],
                [
                    'an unsigned target puts a username before its host',
                    () => '/public/m/redirect?target=https://posthog.com@evil.example/',
                ],
                [
                    'the target is repeated',
                    () => '/public/m/redirect?target=https://a.example/&target=https://b.example/',
                ],
            ])('should return 404 if %s', async (_name, path) => {
                const res = await supertest(app).get(path())
                expect(res.status).toBe(404)

                const messages = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                expect(messages).toHaveLength(0)
            })
        })

        describe('email tracking pixel', () => {
            it('should return a gif image and record an email_opened metric', async () => {
                const phId = signer.generate({
                    functionId: hogFunction.id,
                    id: invocationId,
                    teamId: team.id,
                })
                const res = await supertest(app).get(`/public/m/pixel?ph_id=${phId}`)
                expect(res.status).toBe(200)
                expect(res.headers['content-type']).toBe('image/gif')
                expect(res.body).toEqual(PIXEL_GIF)

                await waitForExpect(() => {
                    const messages = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    expect(messages).toHaveLength(1)
                    expect(messages[0].value).toMatchObject({
                        team_id: team.id,
                        metric_name: 'email_opened',
                        metric_kind: 'email',
                    })
                })
            })

            it('counts a large audience, where most new people do not change the HyperLogLog', async () => {
                const parentRunId = new UUIDT().toString()
                const service = api['emailTrackingService'] as any
                let opened = 0
                for (let index = 0; index < 5000; index++) {
                    const added = await service.newEngagedPeople(parentRunId, `person-${index}`, 'email_opened', 'ses')
                    opened += added[0]?.count ?? 0
                }
                expect(opened).toBeGreaterThan(4900)
                expect(opened).toBeLessThan(5100)
            })

            it.each<[string, (service: any) => void]>([
                [
                    'Redis stalls',
                    (service) =>
                        jest.spyOn(service.engagementRedis, 'useClient').mockReturnValue(new Promise(() => {})),
                ],
                [
                    'Redis rejects',
                    (service) =>
                        jest
                            .spyOn(service.engagementRedis, 'useClient')
                            .mockRejectedValueOnce(new Error('pool exhausted')),
                ],
                [
                    'the team config read fails',
                    (service) =>
                        jest
                            .spyOn(service.teamWorkflowsConfigService, 'shouldCaptureEngagementEvents')
                            .mockRejectedValueOnce(new Error('column does not exist')),
                ],
            ])('still records the open when %s', async (_, fail) => {
                const parentRunId = new UUIDT().toString()
                fail(api['emailTrackingService'])
                const code = signer.generate({
                    functionId: hogFunction.id,
                    id: new UUIDT().toString(),
                    teamId: team.id,
                    parentRunId,
                    distinctId: 'distinct-id',
                })

                const response = await supertest(app).get(`/public/m/pixel?ph_id=${code}`)

                expect(response.status).toBe(200)
                await waitForExpect(() => {
                    const names = mockProducerObserver
                        .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                        .filter(({ value }) => value.app_source_id === parentRunId)
                        .map(({ value }) => value.metric_name)
                    expect(names.filter((name) => name === 'email_opened')).toHaveLength(1)
                })
            })

            it('counts a person once per run however often they open or click', async () => {
                const parentRunId = new UUIDT().toString()
                const phId = (id: string): string =>
                    signer.generate({
                        functionId: hogFunction.id,
                        id,
                        teamId: team.id,
                        parentRunId,
                    })
                const first = phId(new UUIDT().toString())
                const second = phId(new UUIDT().toString())

                for (const code of [first, first, second]) {
                    await supertest(app).get(`/public/m/pixel?ph_id=${code}`)
                }
                await supertest(app).get(`/public/m/redirect?ph_id=${first}&target=https://example.com`)
                await supertest(app).get(`/public/m/redirect?ph_id=${first}&target=https://example.com`)

                await waitForExpect(() => {
                    const counts: Record<string, number> = {}
                    for (const { value } of mockProducerObserver.getProducedKafkaMessagesForTopic(
                        KAFKA_APP_METRICS_2
                    )) {
                        if (value.app_source_id === parentRunId) {
                            counts[value.metric_name as string] =
                                (counts[value.metric_name as string] ?? 0) + (value.count as number)
                        }
                    }
                    expect(counts).toEqual({
                        email_opened: 3,
                        email_opened_by_person: 2,
                        email_link_clicked: 2,
                        email_clicked_by_person: 1,
                    })
                })
            })

            it.each([
                {
                    captureEngagement: undefined,
                    captured: ['$workflows_email_link_clicked', '$workflows_email_opened'],
                },
                { captureEngagement: true, captured: ['$workflows_email_link_clicked', '$workflows_email_opened'] },
                { captureEngagement: false, captured: [] },
            ])(
                'records the open and click of a delivered email, and captures them for the recipient when the send choice is $captureEngagement',
                async ({ captureEngagement, captured }) => {
                    await hub.postgres.query(
                        PostgresUse.COMMON_WRITE,
                        `INSERT INTO workflows_teamworkflowsconfig
                            (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                             email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier)
                         VALUES ($1, true, 'off', '', '', 0)`,
                        [team.id],
                        'test-set-engagement-capture'
                    )
                    const sendId = new UUIDT().toString()
                    const delivered = addTrackingToEmail(
                        '<body><a href="https://example.com/docs">Docs</a></body>',
                        {
                            functionId: hogFunction.id,
                            id: sendId,
                            teamId: team.id,
                            state: {
                                globals: { event: { distinct_id: 'user-1' } },
                                send: {
                                    tracking: {
                                        ...(captureEngagement === undefined ? {} : { captureEngagement }),
                                        clicks: true,
                                    },
                                },
                            },
                        } as any,
                        signer
                    )
                    const pathOf = (url: string): string => `${new URL(url).pathname}${new URL(url).search}`
                    const pixel = delivered.match(/<img src="([^"]+)"/)![1]
                    const link = delivered.match(/<a href="([^"]+)"/)![1].replace(/&amp;/g, '&')
                    const directEventsTracked = async (): Promise<number> =>
                        ((await register.getSingleMetric('email_tracking_events_total')?.get())?.values ?? [])
                            .filter(({ labels }) => labels.source === 'direct')
                            .reduce((total, { value }) => total + value, 0)
                    const trackedBefore = await directEventsTracked()
                    expect((await supertest(app).get(pathOf(pixel))).status).toBe(200)
                    const clicked = await supertest(app).get(pathOf(link))

                    expect(clicked.status).toBe(302)
                    expect(clicked.headers.location).toBe('https://example.com/docs')
                    await waitForExpect(async () => expect(await directEventsTracked()).toBe(trackedBefore + 2))
                    expect(
                        mockProducerObserver
                            .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                            .filter(({ value }) => value.instance_id === sendId)
                            .map(({ value }) => value.metric_name)
                    ).toEqual(expect.arrayContaining(['email_opened', 'email_link_clicked']))
                    expect(
                        mockInternalFetch.mock.calls
                            .map(([, options]) => sentInternalEvent(options))
                            .filter((event) => event.token === team.api_token && event.distinct_id === 'user-1')
                            .map((event) => event.event)
                            .sort()
                    ).toEqual(captured)
                }
            )

            it('should return a 200 even if the tracking code is invalid', async () => {
                const res = await supertest(app).get(`/public/m/pixel?ph_id=invalid-tracking-code`)
                expect(res.status).toBe(200)
                expect(res.headers['content-type']).toBe('image/gif')
                expect(res.body).toEqual(PIXEL_GIF)

                const messages = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                expect(messages).toHaveLength(0)
            })
        })

        describe('SES webhook', () => {
            // The route enforces a real SNS signature; verifying it needs AWS's private key, so we
            // stub the check and let a posted SNS envelope flow through the real handler + service.
            let verifySignatureSpy: jest.SpyInstance
            let captureEngagementSpy: jest.SpyInstance
            let consumer: CdpSesWebhooksConsumer
            const allowedTopics = process.env.SES_ALLOWED_SNS_TOPIC_ARNS

            // The allowlist is read when the API starts, so a test that changes it restarts both.
            const startApiAndConsumer = (): void => {
                api = new CdpApi(hub, createCdpConsumerDeps(hub), {
                    hogQueue: createMockJobQueue(),
                    hogflowQueue: createMockJobQueue(),
                })
                app = setupExpressApp()
                app.use('/', api.router())
                server.close()
                server = app.listen(0, () => {})
                consumer = new CdpSesWebhooksConsumer(hub, createCdpConsumerDeps(hub))
            }

            beforeEach(() => {
                verifySignatureSpy = jest
                    .spyOn(SesWebhookHandler.prototype as any, 'verifySnsSignature')
                    .mockResolvedValue(true)
                captureEngagementSpy = jest.spyOn(TeamWorkflowsConfigService.prototype, 'shouldCaptureEngagementEvents')
                consumer = new CdpSesWebhooksConsumer(hub, createCdpConsumerDeps(hub))
            })

            afterEach(() => {
                verifySignatureSpy.mockRestore()
                captureEngagementSpy.mockRestore()
                if (allowedTopics === undefined) {
                    delete process.env.SES_ALLOWED_SNS_TOPIC_ARNS
                } else {
                    process.env.SES_ALLOWED_SNS_TOPIC_ARNS = allowedTopics
                }
            })

            const postBounce = async ({
                functionId,
                parentRunId,
                workflowVersion,
                transactionalMessageId,
                actionId,
                sentTags,
                messageCreatedMs,
                signedCreatedMs,
                createdHeader,
                headerCode,
                distinctId,
                snsMessageId = new UUIDT().toString(),
                topicArn = 'arn:aws:sns:us-east-1:123456789012:ses-events',
                sesMessage,
                bounceType = 'Permanent',
                recipient = 'user@example.com',
            }: {
                functionId: string
                parentRunId?: string
                workflowVersion?: number
                // Sends the bounce as SES reports it for a transactional email with this message id.
                transactionalMessageId?: string
                actionId?: string
                sentTags?: Record<string, string[]>
                // An unsigned SES tag claiming a creation time, as a forged notification could add.
                messageCreatedMs?: string
                // The creation time the email worker signs into its own header.
                signedCreatedMs?: number
                // Replaces that header's value, as a forged notification could.
                createdHeader?: string
                headerCode?: string
                distinctId?: string
                snsMessageId?: string
                topicArn?: string
                sesMessage?: string
                bounceType?: 'Permanent' | 'Transient'
                recipient?: string
            }): Promise<supertest.Response> => {
                const trackingCode = signer.generate(
                    {
                        functionId,
                        id: transactionalMessageId ?? invocationId,
                        teamId: team.id,
                        parentRunId,
                        workflowVersion,
                        distinctId,
                        ...(actionId ? { state: { actionId } } : {}),
                    },
                    false,
                    workflowVersion !== undefined
                )
                const sesRecord = {
                    eventType: 'Bounce',
                    mail: {
                        timestamp: '2024-01-01T00:00:00.000Z',
                        source: 'sender@posthog.com',
                        messageId: 'ses-message-id',
                        destination: [recipient],
                        headers: [
                            { name: TRACKING_CODE_HEADER_NAME, value: headerCode ?? trackingCode },
                            ...(createdHeader !== undefined || signedCreatedMs !== undefined
                                ? [
                                      {
                                          name: MESSAGE_CREATED_HEADER_NAME,
                                          value:
                                              createdHeader ??
                                              signer.messageCreatedHeaderValue(
                                                  transactionalMessageId ?? invocationId,
                                                  signedCreatedMs!
                                              ),
                                      },
                                  ]
                                : []),
                        ],
                        ...(transactionalMessageId
                            ? {
                                  commonHeaders: { to: [recipient] },
                                  tags: {
                                      ph_email_status: ['true'],
                                      ...sentTags,
                                      ...(messageCreatedMs ? { ph_created_ms: [messageCreatedMs] } : {}),
                                  },
                              }
                            : {}),
                    },
                    bounce: {
                        bounceType,
                        bouncedRecipients: [{ emailAddress: recipient }],
                        timestamp: '2024-01-01T00:00:00.000Z',
                    },
                }
                return await postEnvelope({
                    Type: 'Notification',
                    MessageId: snsMessageId,
                    TopicArn: topicArn,
                    Message: sesMessage ?? JSON.stringify(sesRecord),
                })
            }

            const postEnvelope = async (envelope: Record<string, string>): Promise<supertest.Response> => {
                return await supertest(app)
                    .post('/public/m/ses_webhook')
                    .set('Content-Type', 'text/plain')
                    .send(
                        JSON.stringify({
                            Timestamp: '2024-01-01T00:00:00.000Z',
                            SignatureVersion: '1',
                            Signature: 'stubbed',
                            SigningCertURL: 'https://sns.us-east-1.amazonaws.com/cert.pem',
                            ...envelope,
                        })
                    )
            }

            const recordBounce = async (bounce: Parameters<typeof postBounce>[0]): Promise<void> => {
                expect((await postBounce(bounce)).status).toBe(200)
                await consumer.processBatch(queuedSesNotifications())
            }

            const recordedMetrics = (): [string, number][] =>
                mockProducerObserver
                    .getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    .map((m) => [m.value.metric_name as string, m.value.count as number])

            const bounceMetrics: [string, number][] = [
                ['email_bounced', 1],
                ['email_bounced_hard', 1],
            ]

            const sesTopicArn = 'arn:aws:sns:us-east-1:123456789012:ses-events'
            const otherTopicArn = 'arn:aws:sns:us-east-1:123456789012:other-topic'

            const rawMessage = (value: string): Message => ({
                ...createKafkaMessage(null),
                value: Buffer.from(value),
            })

            const queuedAtStage = async (stage: string): Promise<number> =>
                (await register.getSingleMetric('email_tracking_ses_queued_notifications_total')!.get()).values.find(
                    (v) => v.labels.stage === stage
                )?.value ?? 0

            it.each([
                ['on the replica', false, false],
                ['only on the primary, during replica lag', true, false],
                ['on the replica, while the hog function lookup fails', false, true],
                ['only on the primary, while the hog function lookup fails', true, true],
            ])('writes a hog_flow log entry for a bounce that resolves to a flow %s', async (_, lagging, fail) => {
                const hogFlow = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder().withTeamId(team.id).build()
                )
                if (lagging) {
                    hideHogFlowsFromReplica(hub.postgres, [hogFlow.id])
                }
                if (fail) {
                    jest.spyOn(
                        consumer['emailTrackingService']['hogFunctionManager'],
                        'getHogFunctions'
                    ).mockRejectedValue(new Error('hog function lookup failed'))
                }

                await recordBounce({ functionId: hogFlow.id })

                await waitForExpect(() => {
                    const logs = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
                    expect(logs).toHaveLength(1)
                    expect(logs[0].value).toMatchObject({
                        team_id: team.id,
                        log_source: 'hog_flow',
                        log_source_id: hogFlow.id,
                        instance_id: invocationId,
                        level: 'error',
                    })
                    expect(logs[0].value.message).toContain('Permanent bounce to user@example.com')
                })

                const metrics = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                // Permanent bounces emit the rollup plus the hard-only sub-metric
                expect(metrics.map((m) => m.value.metric_name)).toEqual(['email_bounced', 'email_bounced_hard'])
                expect(metrics[0].value).toMatchObject({
                    team_id: team.id,
                    app_source: 'hog_flow',
                    app_source_id: hogFlow.id,
                    metric_name: 'email_bounced',
                    metric_kind: 'email',
                })
            })

            it('counts a failed primary lookup as a lookup failure for a bounce on a flow only the primary has', async () => {
                const hogFlow = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder().withTeamId(team.id).build()
                )
                hideHogFlowsFromReplica(hub.postgres, [hogFlow.id])
                jest.spyOn(
                    consumer['emailTrackingService']['hogFlowManager'],
                    'getHogFlowsCheckingPrimaryOnMiss'
                ).mockRejectedValue(new Error('primary lookup failed'))
                const lookupFailures = async (): Promise<number> =>
                    (await register.getSingleMetric('email_tracking_errors_total')!.get()).values.find(
                        (v) => v.labels.error_type === 'hog_flow_lookup_failed' && v.labels.source === 'ses'
                    )?.value ?? 0
                const before = await lookupFailures()

                await recordBounce({ functionId: hogFlow.id })

                expect(await lookupFailures()).toBeGreaterThan(before)
                expect(mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)).toHaveLength(0)
            })

            const repeatSendsAt = async (outcome: 'repeat' | 'unchecked'): Promise<number> =>
                (await register.getSingleMetric('email_tracking_repeat_sends_total')!.get()).values.find(
                    (v) => v.labels.outcome === outcome
                )?.value ?? 0

            const postProviderEvent = async ({
                eventType,
                messageTag,
                sesMessageId,
                teamId = team.id,
                actionId = 'action-id',
                transactional = false,
                code = 'signed',
                snsMessageId = new UUIDT().toString(),
            }: {
                eventType: 'Send' | 'Delivery' | 'Bounce'
                messageTag: string
                sesMessageId: string
                teamId?: number
                actionId?: string | null
                transactional?: boolean
                code?: 'signed' | 'unsigned' | 'test send'
                snsMessageId?: string
            }): Promise<void> => {
                const signedCode = signer.generate(
                    {
                        functionId: 'flow-id',
                        id: invocationId,
                        teamId,
                        ...(actionId ? { state: { actionId } } : {}),
                    },
                    code === 'test send'
                )
                const trackingCode = code === 'unsigned' ? signedCode.split('.')[0] : signedCode
                const response = await postEnvelope({
                    Type: 'Notification',
                    MessageId: snsMessageId,
                    TopicArn: sesTopicArn,
                    Message: JSON.stringify({
                        eventType,
                        mail: {
                            timestamp: '2024-01-01T00:00:00.000Z',
                            source: 'sender@posthog.com',
                            messageId: sesMessageId,
                            destination: ['user@example.com'],
                            headers: [{ name: TRACKING_CODE_HEADER_NAME, value: trackingCode }],
                            tags: {
                                ph_msg: [messageTag],
                                ...(transactional ? { [SES_EMAIL_STATUS_TAG]: ['true'] } : {}),
                            },
                        },
                        ...(eventType === 'Delivery'
                            ? {
                                  delivery: {
                                      timestamp: '2024-01-01T00:00:01.000Z',
                                      recipients: ['user@example.com'],
                                  },
                              }
                            : {}),
                        ...(eventType === 'Bounce'
                            ? {
                                  bounce: {
                                      bounceType: 'Transient',
                                      bouncedRecipients: [{ emailAddress: 'user@example.com' }],
                                      timestamp: '2024-01-01T00:00:01.000Z',
                                  },
                              }
                            : {}),
                    }),
                })
                expect(response.status).toBe(200)
            }

            describe('counting repeat sends', () => {
                const startWithAllowedTopics = (topics: string): void => {
                    process.env.SES_ALLOWED_SNS_TOPIC_ARNS = topics
                    startApiAndConsumer()
                }

                it.each([
                    ['from an allowed SNS topic', sesTopicArn, 1],
                    ['nothing when no SNS topic is allowed', '', 0],
                ])(
                    'counts a second provider message of one workflow step, transactional runs included, once, from its Send, Delivery or Bounce, and only within its team, %s',
                    async (_desc, allowedTopics, perRepeat) => {
                        startWithAllowedTopics(allowedTopics)
                        const repeatsFrom = async (post: () => Promise<void>): Promise<number> => {
                            mockProducerObserver.resetKafkaProducer()
                            const before = await repeatSendsAt('repeat')
                            await post()
                            await consumer.processBatch(queuedSesNotifications())
                            return (await repeatSendsAt('repeat')) - before
                        }
                        const stepTag = new UUIDT().toString()
                        const transactionalTag = new UUIDT().toString()
                        const bouncedTag = new UUIDT().toString()
                        const destinationTag = new UUIDT().toString()
                        const transactional = {
                            messageTag: transactionalTag,
                            actionId: 'email-step',
                            transactional: true,
                        }
                        const destination = {
                            eventType: 'Send' as const,
                            messageTag: destinationTag,
                            actionId: null,
                            transactional: true,
                        }
                        const untrusted = {
                            eventType: 'Send' as const,
                            messageTag: new UUIDT().toString(),
                            code: 'unsigned' as const,
                        }
                        const testSend = {
                            eventType: 'Send' as const,
                            messageTag: new UUIDT().toString(),
                            code: 'test send' as const,
                        }

                        const firstSend = new UUIDT().toString()
                        expect(
                            await repeatsFrom(async () => {
                                await postProviderEvent({
                                    eventType: 'Send',
                                    messageTag: stepTag,
                                    sesMessageId: firstSend,
                                })
                                await postProviderEvent({
                                    eventType: 'Delivery',
                                    messageTag: stepTag,
                                    sesMessageId: firstSend,
                                })
                                await postProviderEvent({
                                    eventType: 'Send',
                                    messageTag: stepTag,
                                    sesMessageId: new UUIDT().toString(),
                                    teamId: team.id + 1,
                                })
                                for (const send of [
                                    destination,
                                    untrusted,
                                    testSend,
                                    testSend,
                                    untrusted,
                                    destination,
                                ]) {
                                    await postProviderEvent({ ...send, sesMessageId: new UUIDT().toString() })
                                }
                                for (const actionId of ['email-step', 'other-email-step']) {
                                    await postProviderEvent({
                                        ...transactional,
                                        actionId,
                                        eventType: 'Send',
                                        sesMessageId: new UUIDT().toString(),
                                    })
                                }
                                await postProviderEvent({
                                    eventType: 'Send',
                                    messageTag: bouncedTag,
                                    sesMessageId: new UUIDT().toString(),
                                })
                            })
                        ).toBe(0)

                        const secondSend = new UUIDT().toString()
                        const secondSendNotification = new UUIDT().toString()
                        expect(
                            await repeatsFrom(async () => {
                                for (const eventType of ['Send', 'Send', 'Delivery'] as const) {
                                    await postProviderEvent({
                                        eventType,
                                        messageTag: stepTag,
                                        sesMessageId: secondSend,
                                        snsMessageId: eventType === 'Send' ? secondSendNotification : undefined,
                                    })
                                }
                            })
                        ).toBe(perRepeat)
                        expect(
                            await repeatsFrom(() =>
                                postProviderEvent({
                                    ...transactional,
                                    eventType: 'Delivery',
                                    sesMessageId: new UUIDT().toString(),
                                })
                            )
                        ).toBe(perRepeat)
                        expect(
                            await repeatsFrom(() =>
                                postProviderEvent({
                                    eventType: 'Bounce',
                                    messageTag: bouncedTag,
                                    sesMessageId: new UUIDT().toString(),
                                })
                            )
                        ).toBe(perRepeat)
                    }
                )

                it('finishes the repeat check before a recording failure fails the batch, and counts the repeat once across the redelivery', async () => {
                    startWithAllowedTopics(sesTopicArn)
                    const messageTag = new UUIDT().toString()
                    await postProviderEvent({ eventType: 'Send', messageTag, sesMessageId: new UUIDT().toString() })
                    await consumer.processBatch(queuedSesNotifications())
                    mockProducerObserver.resetKafkaProducer()
                    jest.spyOn(consumer['emailTrackingService'], 'trackMetric').mockRejectedValueOnce(
                        new Error('metrics down')
                    )
                    const before = await repeatSendsAt('repeat')
                    await postProviderEvent({ eventType: 'Bounce', messageTag, sesMessageId: new UUIDT().toString() })
                    const batch = queuedSesNotifications()

                    await expect(consumer.processBatch(batch)).rejects.toThrow('metrics down')
                    expect(await repeatSendsAt('repeat')).toBe(before + 1)
                    await consumer.processBatch(batch)
                    expect(await repeatSendsAt('repeat')).toBe(before + 1)
                })

                it('writes the suppression list without waiting, counts the stalled check unchecked, and checks again on a new client, when Redis stops answering mid-call', async () => {
                    startWithAllowedTopics(sesTopicArn)
                    const valkey = new StallingValkeyProxy({
                        host: defaultConfig.CDP_REDIS_HOST,
                        port: defaultConfig.CDP_REDIS_PORT,
                    })
                    const silentRedis = createRedisV2PoolFromConfig({
                        connection: {
                            url: '127.0.0.1',
                            options: {
                                port: await valkey.start(),
                                password: defaultConfig.CDP_REDIS_PASSWORD,
                                retryStrategy: () => null,
                            },
                            name: 'ses-repeat-sends-stall',
                            exitOnRepeatedErrors: false,
                        },
                        poolMinSize: 0,
                        poolMaxSize: 1,
                        acquireTimeoutMillis: 30_000,
                    })
                    jest.spyOn(consumer.redis, 'useClient').mockImplementation(silentRedis.useClient)
                    const checkedTag = new UUIDT().toString()
                    const softBounceRows = async (): Promise<unknown[]> =>
                        (
                            await hub.postgres.query(
                                PostgresUse.COMMON_READ,
                                `SELECT identifier, transient_bounce_count FROM posthog_messagesuppression WHERE team_id = $1`,
                                [team.id],
                                'test-read-suppression'
                            )
                        ).rows
                    const processQueued = async (post: () => Promise<void>): Promise<void> => {
                        mockProducerObserver.resetKafkaProducer()
                        await post()
                        await consumer.processBatch(queuedSesNotifications())
                    }
                    const uncheckedBefore = await repeatSendsAt('unchecked')
                    const repeatBefore = await repeatSendsAt('repeat')
                    const recordedBefore = await queuedAtStage('recorded')

                    try {
                        await processQueued(() =>
                            postProviderEvent({
                                eventType: 'Send',
                                messageTag: checkedTag,
                                sesMessageId: new UUIDT().toString(),
                            })
                        )
                        expect(await repeatSendsAt('unchecked')).toBe(uncheckedBefore)

                        valkey.stopAnswering()
                        mockProducerObserver.resetKafkaProducer()
                        await postProviderEvent({
                            eventType: 'Bounce',
                            messageTag: new UUIDT().toString(),
                            sesMessageId: new UUIDT().toString(),
                        })
                        const stalledBatchStarted = Date.now()
                        const stalledBatch = consumer.processBatch(queuedSesNotifications())
                        await waitForExpect(
                            async () =>
                                expect(await softBounceRows()).toEqual([
                                    { identifier: 'user@example.com', transient_bounce_count: 1 },
                                ]),
                            2_000,
                            20
                        )
                        expect(await repeatSendsAt('unchecked')).toBe(uncheckedBefore)
                        await stalledBatch
                        expect(Date.now() - stalledBatchStarted).toBeLessThan(3_000)
                        expect(await queuedAtStage('recorded')).toBe(recordedBefore + 2)
                        expect(await repeatSendsAt('unchecked')).toBe(uncheckedBefore + 1)

                        valkey.answerNewConnections()
                        await processQueued(() =>
                            postProviderEvent({
                                eventType: 'Send',
                                messageTag: checkedTag,
                                sesMessageId: new UUIDT().toString(),
                            })
                        )
                        expect(await repeatSendsAt('repeat')).toBe(repeatBefore + 1)
                        expect(await repeatSendsAt('unchecked')).toBe(uncheckedBefore + 1)
                    } finally {
                        valkey.stop()
                    }
                })
            })

            const sentAt = Date.UTC(2026, 0, 2, 3, 4, 5, 678)
            const keyedMessageId = uuidv5('a-key', '6ba7b811-9dad-11d1-80b4-00c04fd430c8')
            describe('dated by the message', () => {
                beforeEach(() => pinDate(sentAt + 60 * 60 * 1000))
                afterEach(() => jest.useRealTimers())

                it.each([
                    ['dated by its message id', new UUIDT(sentAt).toString(), undefined, undefined],
                    ['of a keyed send, dated by its signed creation header', keyedMessageId, sentAt, undefined],
                    [
                        'of a keyed send, dated by its signed header though an unsigned tag claims another day',
                        keyedMessageId,
                        sentAt,
                        String(sentAt - 3 * 24 * 60 * 60 * 1000),
                    ],
                ])(
                    'records the bounced status of a transactional email %s',
                    async (_desc, messageId, signedCreatedMs, messageCreatedMs) => {
                        const hogFlow = await insertHogFlow(
                            hub.postgres,
                            new FixtureHogFlowBuilder().withTeamId(team.id).build()
                        )

                        await recordBounce({
                            functionId: hogFlow.id,
                            transactionalMessageId: messageId,
                            signedCreatedMs,
                            messageCreatedMs,
                        })

                        // Recording flushes the status row before the batch completes.
                        expect(mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_EMAIL_STATUS)).toEqual([
                            expect.objectContaining({
                                key: messageId,
                                value: expect.objectContaining({
                                    team_id: team.id,
                                    message_id: messageId,
                                    status: 'bounced',
                                    reason: 'hard',
                                    created_at: '2026-01-02 03:04:05.678000',
                                }),
                            }),
                        ])
                    }
                )

                it.each<[string, number | undefined, string | undefined, () => string | undefined]>([
                    ['its signed time lies in the far future', Date.UTC(2200, 0, 1), undefined, () => undefined],
                    ['it carries only an unsigned tag', undefined, String(sentAt), () => undefined],
                    [
                        'its header time was changed',
                        undefined,
                        undefined,
                        () =>
                            signer
                                .messageCreatedHeaderValue(keyedMessageId, sentAt)
                                .replace(String(sentAt), String(sentAt - 24 * 60 * 60 * 1000)),
                    ],
                    [
                        'its header was signed for another message',
                        undefined,
                        undefined,
                        () => signer.messageCreatedHeaderValue(new UUIDT(sentAt).toString(), sentAt),
                    ],
                ])(
                    'records no status for a keyed send when %s',
                    async (_desc, signedCreatedMs, messageCreatedMs, createdHeader) => {
                        const hogFlow = await insertHogFlow(
                            hub.postgres,
                            new FixtureHogFlowBuilder().withTeamId(team.id).build()
                        )

                        await recordBounce({
                            functionId: hogFlow.id,
                            transactionalMessageId: keyedMessageId,
                            signedCreatedMs,
                            messageCreatedMs,
                            createdHeader: createdHeader(),
                        })

                        expect(mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_EMAIL_STATUS)).toEqual([])
                    }
                )
            })

            describe('after a keyed message has expired', () => {
                beforeEach(() => pinDate(sentAt + 40 * 24 * 60 * 60 * 1000))
                afterEach(() => jest.useRealTimers())

                it('records no fresh-dated status for it, whatever its tag claims', async () => {
                    const hogFlow = await insertHogFlow(
                        hub.postgres,
                        new FixtureHogFlowBuilder().withTeamId(team.id).build()
                    )

                    await recordBounce({
                        functionId: hogFlow.id,
                        transactionalMessageId: keyedMessageId,
                        signedCreatedMs: sentAt,
                        messageCreatedMs: String(Date.now()),
                    })

                    expect(mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_EMAIL_STATUS)).toEqual([])
                })
            })

            it.each<[string, Record<string, unknown>, Record<string, string[]>, boolean, Record<string, unknown>]>([
                [
                    'a template send',
                    { template_uuid: 'template-1' },
                    { ph_template_id: ['template-1'] },
                    true,
                    { $email_template_id: 'template-1' },
                ],
                [
                    'a template send whose step was pointed at another template before the bounce',
                    { template_uuid: 'template-2' },
                    { ph_template_id: ['template-1'] },
                    true,
                    { $email_template_id: 'template-1' },
                ],
                [
                    'a code send by key',
                    { template_key: 'welcome' },
                    { ph_template_key: ['welcome'] },
                    true,
                    { $email_template_key: 'welcome' },
                ],
                [
                    'a code send its caller tagged',
                    { template_key: 'welcome' },
                    { ph_template_key: ['welcome'], ph_tag_plan: ['pro'] },
                    true,
                    { $email_template_key: 'welcome', $email_tags: { plan: 'pro' } },
                ],
                ['a template send that carried no template tags', { template_uuid: 'template-1' }, {}, true, {}],
                ['a transactional workflow saved without a name', {}, {}, true, {}],
                ['a workflow email made from a template', { template_uuid: 'template-1' }, {}, false, {}],
            ])(
                'names the email on the bounced event of %s',
                async (_name, emailConfig, sentTags, transactional, identity) => {
                    hub.CDP_EMAIL_TEMPLATE_TAGS_TEAMS = String(team.id)
                    consumer = new CdpSesWebhooksConsumer(hub, createCdpConsumerDeps(hub))
                    const hogFlow = await insertHogFlow(
                        hub.postgres,
                        new FixtureHogFlowBuilder()
                            .withTeamId(team.id)
                            .withWorkflow({
                                actions: {
                                    trigger: { type: 'trigger', config: { type: 'event', filters: {} } },
                                    email: {
                                        type: 'function_email',
                                        config: { template_id: 'template-email', inputs: {}, ...emailConfig },
                                    },
                                },
                                edges: [{ from: 'trigger', to: 'email', type: 'continue' }],
                            })
                            .build()
                    )
                    await hub.postgres.query(
                        PostgresUse.COMMON_WRITE,
                        `INSERT INTO workflows_teamworkflowsconfig
                        (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                         email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier)
                     VALUES ($1, true, 'off', '', '', 0)`,
                        [team.id],
                        'test-set-engagement-capture'
                    )

                    await recordBounce({
                        functionId: hogFlow.id,
                        actionId: 'email',
                        sentTags,
                        distinctId: 'distinct-id',
                        transactionalMessageId: transactional ? new UUIDT().toString() : undefined,
                    })

                    const bounced = mockInternalFetch.mock.calls
                        .map(([, options]) => sentInternalEvent(options))
                        .find(({ event }) => event === '$workflows_email_bounced')
                    expect(
                        Object.fromEntries(
                            Object.entries(bounced?.properties as Record<string, unknown>).filter(
                                ([key]) => key.startsWith('$email_template_') || key === '$email_tags'
                            )
                        )
                    ).toStrictEqual(identity)
                }
            )

            it.each<[string, (service: any) => void]>([
                [
                    'reading the team config',
                    (service) =>
                        jest
                            .spyOn(service.teamWorkflowsConfigService, 'shouldCaptureEngagementEvents')
                            .mockRejectedValueOnce(new Error('column does not exist')),
                ],
                [
                    'queueing the engagement event',
                    (service) => {
                        jest.spyOn(
                            service.teamWorkflowsConfigService,
                            'shouldCaptureEngagementEvents'
                        ).mockResolvedValue(true)
                        jest.spyOn(service.capturedEventsService, 'queueEvent').mockRejectedValueOnce(
                            new Error('team lookup failed')
                        )
                    },
                ],
            ])(
                'fails the batch so Kafka redelivers it, and counts the notification once, when the first attempt fails %s',
                async (_, failFirstAttempt) => {
                    failFirstAttempt(consumer['emailTrackingService'])
                    expect((await postBounce({ functionId: hogFunction.id, distinctId: 'distinct-id' })).status).toBe(
                        200
                    )
                    const failedBefore = await queuedAtStage('failed')

                    await expect(consumer.processBatch(queuedSesNotifications())).rejects.toThrow()
                    expect(await queuedAtStage('failed')).toBe(failedBefore + 1)
                    await consumer.processBatch(queuedSesNotifications())

                    expect(recordedMetrics()).toEqual(bounceMetrics)
                }
            )

            it('counts a soft bounce once when Kafka redelivers its batch', async () => {
                await postBounce({ functionId: hogFunction.id, recipient: 'soft@example.com', bounceType: 'Transient' })
                const batch = queuedSesNotifications()

                await consumer.processBatch(batch)
                await consumer.processBatch(batch)

                const rows = await hub.postgres.query(
                    PostgresUse.COMMON_READ,
                    `SELECT identifier, transient_bounce_count FROM posthog_messagesuppression WHERE team_id = $1`,
                    [team.id],
                    'test-read-suppression'
                )
                expect(rows.rows).toEqual([{ identifier: 'soft@example.com', transient_bounce_count: 1 }])
            })

            it.each<[string, (snsMessageId: string) => Promise<void>]>([
                [
                    'Kafka redelivers its batch',
                    async (snsMessageId) => {
                        await postBounce({ functionId: hogFunction.id, snsMessageId })
                        const batch = queuedSesNotifications()
                        await consumer.processBatch(batch)
                        await consumer.processBatch(batch)
                    },
                ],
                [
                    'SNS delivers it again in a later batch',
                    async (snsMessageId) => {
                        await recordBounce({ functionId: hogFunction.id, snsMessageId })
                        await postBounce({ functionId: hogFunction.id, snsMessageId })
                        await consumer.processBatch(queuedSesNotifications().slice(1))
                    },
                ],
                [
                    'SNS delivers it twice into one batch',
                    async (snsMessageId) => {
                        await postBounce({ functionId: hogFunction.id, snsMessageId })
                        await recordBounce({ functionId: hogFunction.id, snsMessageId })
                    },
                ],
            ])('records a notification once when %s', async (_, deliver) => {
                const redeliveredBefore = await queuedAtStage('redelivered')

                await deliver(new UUIDT().toString())

                expect(recordedMetrics()).toEqual(bounceMetrics)
                expect(await queuedAtStage('redelivered')).toBe(redeliveredBefore + 1)
            })

            it.each([
                {
                    eventType: 'Bounce',
                    postNotification: (snsMessageId: string) =>
                        postBounce({ functionId: hogFunction.id, snsMessageId }),
                    minTtl: 24 * 60 * 60,
                    maxTtl: 25 * 60 * 60,
                    metrics: bounceMetrics,
                },
                {
                    eventType: 'Delivery',
                    postNotification: (snsMessageId: string) =>
                        postEnvelope({
                            Type: 'Notification',
                            MessageId: snsMessageId,
                            TopicArn: sesTopicArn,
                            Message: JSON.stringify({
                                eventType: 'Delivery',
                                mail: {
                                    timestamp: '2024-01-01T00:00:00.000Z',
                                    source: 'sender@example.com',
                                    messageId: 'ses-message-id',
                                    destination: ['recipient@example.com'],
                                },
                                delivery: { timestamp: '2024-01-01T00:00:00.000Z' },
                            }),
                        }),
                    minTtl: 59 * 60,
                    maxTtl: 60 * 60,
                    metrics: [],
                },
            ])(
                'keeps the $eventType mark TTL when a redelivery fails its flush',
                async ({ postNotification, minTtl, maxTtl, metrics }) => {
                    const snsMessageId = new UUIDT().toString()
                    const mark = `@posthog/ses-notification-recorded/${snsMessageId}`
                    expect((await postNotification(snsMessageId)).status).toBe(200)
                    const batch = queuedSesNotifications()
                    const redeliveredBefore = await queuedAtStage('redelivered')
                    await consumer.processBatch(batch)
                    const writtenTtl = await consumer.redis.useClient({ name: 'test-read-mark' }, (client) =>
                        client.ttl(mark)
                    )
                    expect(writtenTtl).toBeGreaterThan(minTtl)
                    expect(writtenTtl).toBeLessThanOrEqual(maxTtl)
                    await consumer.redis.useClient({ name: 'test-shorten-mark' }, (client) => client.expire(mark, 5))
                    jest.spyOn(
                        consumer['emailTrackingService']['hogFunctionMonitoringService'],
                        'flush'
                    ).mockRejectedValueOnce(new Error('broker unavailable'))

                    await expect(consumer.processBatch(batch)).rejects.toThrow('broker unavailable')

                    const ttl = await consumer.redis.useClient({ name: 'test-read-mark' }, (client) => client.ttl(mark))
                    expect(ttl).toBeGreaterThan(minTtl)
                    expect(ttl).toBeLessThanOrEqual(maxTtl)
                    expect(await queuedAtStage('redelivered')).toBe(redeliveredBefore + 1)
                    expect(recordedMetrics()).toEqual(metrics)
                }
            )

            const marksUnavailable = async (): Promise<number> =>
                (
                    await register.getSingleMetric('email_tracking_ses_recorded_marks_unavailable_total')!.get()
                ).values.reduce((sum, { value }) => sum + value, 0)

            it.each<[string, () => Promise<[Error | null, unknown][] | null>]>([
                ['fails', () => Promise.reject(new Error('pool exhausted'))],
                ['answers nothing', () => Promise.resolve(null)],
                ['refuses the commands', () => Promise.resolve([[new Error('OOM command not allowed'), null]])],
            ])(
                'records a redelivered notification again, and counts Redis unavailable, when Redis %s',
                async (_, answer) => {
                    jest.spyOn(consumer.redis, 'usePipeline').mockImplementation(answer)
                    const unavailableBefore = await marksUnavailable()
                    await postBounce({ functionId: hogFunction.id })
                    const batch = queuedSesNotifications()

                    await consumer.processBatch(batch)
                    await consumer.processBatch(batch)

                    expect(recordedMetrics()).toEqual([...bounceMetrics, ...bounceMetrics])
                    expect(await marksUnavailable()).toBe(unavailableBefore + 4)
                }
            )

            it('records a redelivered notification again, without stalling the batch, when Redis stops answering', async () => {
                const valkey = new StallingValkeyProxy({
                    host: defaultConfig.CDP_REDIS_HOST,
                    port: defaultConfig.CDP_REDIS_PORT,
                })
                const silentRedis = createRedisV2PoolFromConfig({
                    connection: {
                        url: '127.0.0.1',
                        options: {
                            port: await valkey.start(),
                            password: defaultConfig.CDP_REDIS_PASSWORD,
                            retryStrategy: () => null,
                        },
                        name: 'ses-recorded-marks-stall',
                        exitOnRepeatedErrors: false,
                    },
                    poolMinSize: 0,
                    poolMaxSize: 1,
                    acquireTimeoutMillis: 30_000,
                })
                valkey.stopAnswering()
                jest.spyOn(consumer.redis, 'usePipeline').mockImplementation(silentRedis.usePipeline)
                const unavailableBefore = await marksUnavailable()
                await postBounce({ functionId: hogFunction.id })
                const batch = queuedSesNotifications()

                try {
                    await consumer.processBatch(batch)
                    await consumer.processBatch(batch)
                } finally {
                    valkey.stop()
                }

                expect(recordedMetrics()).toEqual([...bounceMetrics, ...bounceMetrics])
                expect(await marksUnavailable()).toBe(unavailableBefore + 4)
            })

            it('answers 200 and queues the envelope by its MessageId without recording it', async () => {
                const snsMessageId = new UUIDT().toString()

                const res = await postBounce({ functionId: hogFunction.id, snsMessageId })

                expect(res.status).toBe(200)
                const queued = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_CDP_SES_WEBHOOKS)
                expect(queued).toEqual([
                    expect.objectContaining({
                        key: snsMessageId,
                        value: expect.objectContaining({ Type: 'Notification', MessageId: snsMessageId }),
                    }),
                ])
                expect(recordedMetrics()).toEqual([])
            })

            it('answers 403 and queues nothing when the signature is invalid', async () => {
                verifySignatureSpy.mockResolvedValue(false)

                const res = await postBounce({ functionId: hogFunction.id })

                expect(res.status).toBe(403)
                expect(queuedSesNotifications()).toEqual([])
            })

            it('answers 403 and queues nothing for a topic outside the allowlist', async () => {
                process.env.SES_ALLOWED_SNS_TOPIC_ARNS = sesTopicArn
                startApiAndConsumer()

                const res = await postBounce({ functionId: hogFunction.id, topicArn: otherTopicArn })

                expect(res.status).toBe(403)
                expect(queuedSesNotifications()).toEqual([])
            })

            it('confirms a subscription on the request and queues nothing', async () => {
                const subscribeUrl = 'https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&Token=t'

                const res = await postEnvelope({
                    Type: 'SubscriptionConfirmation',
                    MessageId: new UUIDT().toString(),
                    Token: 't',
                    TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-events',
                    Message: 'You have chosen to subscribe to the topic.',
                    SubscribeURL: subscribeUrl,
                })

                expect(res.status).toBe(200)
                expect(mockFetch).toHaveBeenCalledWith(subscribeUrl)
                expect(queuedSesNotifications()).toEqual([])
            })

            it('answers 500 so SNS retries when the produce fails', async () => {
                mockProducerObserver.produceSpy.mockRejectedValueOnce(new Error('broker unavailable'))

                const res = await postBounce({ functionId: hogFunction.id })

                expect(res.status).toBe(500)
            })

            it('produces the metrics and logs of a whole batch in one flush before the batch resolves', async () => {
                const hogFlow = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder().withTeamId(team.id).build()
                )
                for (let i = 0; i < 3; i++) {
                    await postBounce({ functionId: hogFlow.id })
                }
                const flush = jest.spyOn(consumer['emailTrackingService']['hogFunctionMonitoringService'], 'flush')

                await consumer.processBatch(queuedSesNotifications())

                expect(flush).toHaveBeenCalledTimes(1)
                expect(recordedMetrics()).toEqual([
                    ['email_bounced', 3],
                    ['email_bounced_hard', 3],
                ])
                expect(mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)).toHaveLength(3)
            })

            it('fails the batch so Kafka redelivers it when the flush fails, and records it again on redelivery', async () => {
                await postBounce({ functionId: hogFunction.id })
                jest.spyOn(
                    consumer['emailTrackingService']['hogFunctionMonitoringService'],
                    'flush'
                ).mockRejectedValueOnce(new Error('broker unavailable'))
                const batch = queuedSesNotifications()
                const redeliveredBefore = await queuedAtStage('redelivered')

                await expect(consumer.processBatch(batch)).rejects.toThrow('broker unavailable')
                await consumer.processBatch(batch)

                expect(await queuedAtStage('redelivered')).toBe(redeliveredBefore)
            })

            it('flushes the notifications that recorded before it fails the batch, and counts them once when Kafka redelivers it', async () => {
                const parentRunId = new UUIDT().toString()
                const failingId = new UUIDT().toString()
                await postEnvelope({
                    Type: 'Notification',
                    MessageId: failingId,
                    TopicArn: sesTopicArn,
                    Message: JSON.stringify({
                        eventType: 'Open',
                        mail: {
                            timestamp: '2024-01-01T00:00:00.000Z',
                            source: 'sender@posthog.com',
                            messageId: 'ses-message-id',
                            destination: ['user@example.com'],
                            headers: [
                                {
                                    name: TRACKING_CODE_HEADER_NAME,
                                    value: signer.generate({
                                        functionId: hogFunction.id,
                                        id: new UUIDT().toString(),
                                        teamId: team.id,
                                        parentRunId,
                                    }),
                                },
                            ],
                        },
                        open: { timestamp: '2024-01-01T00:00:00.000Z' },
                    }),
                })
                await postBounce({ functionId: hogFunction.id })
                const service = consumer['emailTrackingService']
                const record = service.recordQueuedSesNotification.bind(service)
                let failed = false
                jest.spyOn(service, 'recordQueuedSesNotification').mockImplementation((envelope, reconcileDeadline) => {
                    if (envelope.MessageId === failingId && !failed) {
                        failed = true
                        return Promise.reject(new Error('datastore down'))
                    }
                    return record(envelope, reconcileDeadline)
                })
                const batch = queuedSesNotifications()

                await expect(consumer.processBatch(batch)).rejects.toThrow('datastore down')
                expect(recordedMetrics()).toEqual(bounceMetrics)
                await consumer.processBatch(batch)

                expect(recordedMetrics()).toEqual([
                    ...bounceMetrics,
                    ['email_opened', 1],
                    ['email_opened_by_person', 1],
                ])
            })

            it('records at most 10 notifications at a time and starts none after one fails', async () => {
                const pending: { resolve: (skip: null) => void; reject: (error: Error) => void }[] = []
                jest.spyOn(consumer as any, 'record').mockImplementation(
                    () => new Promise((resolve, reject) => pending.push({ resolve, reject }))
                )
                const flush = jest.spyOn(consumer['emailTrackingService'], 'flush')
                let settled = false
                const batch = consumer
                    .processBatch(Array.from({ length: 25 }, () => createKafkaMessage(null)))
                    .finally(() => {
                        settled = true
                    })
                const tick = (): Promise<void> => new Promise((resolve) => setImmediate(resolve))

                await tick()
                expect(pending).toHaveLength(10)

                pending[0].resolve(null)
                await tick()
                expect(pending).toHaveLength(11)

                pending[1].reject(new Error('datastore down'))
                await tick()
                expect(pending).toHaveLength(11)
                expect(settled).toBe(false)
                expect(flush).not.toHaveBeenCalled()

                pending.slice(2).forEach(({ resolve }) => resolve(null))
                await expect(batch).rejects.toThrow('datastore down')
                expect(pending).toHaveLength(11)
                expect(flush).toHaveBeenCalledTimes(1)
            })

            it('queues a sensitive email click without its subject or link secrets and still records it', async () => {
                const trackingCode = signer.generate({
                    functionId: hogFunction.id,
                    id: invocationId,
                    teamId: team.id,
                })
                const subject = 'Your login code is 482913'
                await postEnvelope({
                    Type: 'Notification',
                    MessageId: new UUIDT().toString(),
                    TopicArn: sesTopicArn,
                    Message: JSON.stringify({
                        eventType: 'Click',
                        mail: {
                            timestamp: '2024-01-01T00:00:00.000Z',
                            source: 'sender@posthog.com',
                            messageId: 'ses-message-id',
                            destination: ['user@example.com'],
                            headers: [
                                { name: TRACKING_CODE_HEADER_NAME, value: trackingCode },
                                { name: 'Subject', value: subject },
                            ],
                            commonHeaders: { subject },
                            tags: { ph_sensitive: ['true'] },
                        },
                        click: {
                            link: 'https://app.example.com/reset/Xk3pR9mQ2a?token=s3cret',
                            timestamp: '2024-01-01T00:00:00.000Z',
                        },
                    }),
                })

                const queued = queuedSesNotifications()
                const queuedValue = queued.map((m) => m.value?.toString()).join()
                expect(queuedValue).not.toContain('482913')
                expect(queuedValue).not.toContain('s3cret')
                expect(queuedValue).not.toContain('Xk3pR9mQ2a')

                await consumer.processBatch(queued)

                const clicks = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                expect(clicks.map((m) => [m.value.metric_name, m.value.count])).toEqual([['email_link_clicked', 1]])
            })

            it.each<[string, () => Promise<Message>]>([
                ['is not JSON', () => Promise.resolve(rawMessage('not json'))],
                ['is not an SNS envelope', () => Promise.resolve(rawMessage('{}'))],
                [
                    'fails the SES event schema',
                    async () => {
                        await postBounce({
                            functionId: hogFunction.id,
                            sesMessage: JSON.stringify({ eventType: 'Bounce' }),
                        })
                        return queuedSesNotifications()[0]
                    },
                ],
                [
                    'recording rejects',
                    async () => {
                        await postBounce({ functionId: hogFunction.id, topicArn: otherTopicArn })
                        process.env.SES_ALLOWED_SNS_TOPIC_ARNS = sesTopicArn
                        startApiAndConsumer()
                        return queuedSesNotifications()[0]
                    },
                ],
            ])('skips a message that %s and records the rest of the batch', async (_, failingMessage) => {
                const failing = await failingMessage()
                await postBounce({ functionId: hogFunction.id })
                const recordable = queuedSesNotifications().at(-1)!
                const skippedBefore = await queuedAtStage('skipped')

                await consumer.processBatch([failing, recordable])

                expect(recordedMetrics()).toEqual(bounceMetrics)
                expect(await queuedAtStage('skipped')).toBe(skippedBefore + 1)
            })

            it('records the metric but writes no log entry and reads no workflow from the primary when the bounce resolves to a hog_function', async () => {
                const query = jest.spyOn(hub.postgres, 'query')

                await recordBounce({ functionId: hogFunction.id })

                await waitForExpect(() => {
                    const metrics = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    // Permanent bounces emit the rollup plus the hard-only sub-metric
                    expect(metrics.map((m) => m.value.metric_name)).toEqual(['email_bounced', 'email_bounced_hard'])
                    expect(metrics[0].value).toMatchObject({
                        team_id: team.id,
                        metric_name: 'email_bounced',
                    })
                })

                const logs = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
                expect(logs).toHaveLength(0)
                expect(
                    query.mock.calls.filter(
                        ([target, , , tag]) => target === PostgresUse.COMMON_WRITE && tag === 'fetchHogFlows'
                    )
                ).toHaveLength(0)
            })

            it('attributes the bounce to the version that sent it, not the version live when it lands', async () => {
                // The workflow has been republished since the send. Reading the version off the flow
                // manager here would blame v5 for v2's bounce — which is precisely the comparison
                // ("did the new version bounce more?") the versioned series exists to answer.
                const hogFlow = await insertHogFlow(hub.postgres, {
                    ...new FixtureHogFlowBuilder().withTeamId(team.id).build(),
                    version: 5,
                })

                await recordBounce({ functionId: hogFlow.id, workflowVersion: 2 })

                await waitForExpect(() => {
                    const metrics = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_APP_METRICS_2)
                    const versioned = metrics.filter((m) => m.value.app_source === 'hog_flow_version')
                    // Permanent bounces emit the rollup plus the hard-only sub-metric, so both mirror.
                    expect(versioned.map((m) => m.value.app_source_id)).toEqual([`${hogFlow.id}/2`, `${hogFlow.id}/2`])
                    // Mirrored, not moved — the version-agnostic series every existing reader uses
                    // still carries the same two rows.
                    expect(
                        metrics.filter((m) => m.value.app_source === 'hog_flow').map((m) => m.value.metric_name)
                    ).toEqual(['email_bounced', 'email_bounced_hard'])
                })
            })

            const sendEmail = async ({
                teamCaptures,
                captureEngagement,
                transactional = false,
            }: {
                teamCaptures: boolean
                captureEngagement?: boolean
                transactional?: boolean
            }): Promise<{ hogFlowId: string; headerCode: string; tags: Record<string, string[]> }> => {
                await hub.postgres.query(
                    PostgresUse.COMMON_WRITE,
                    `INSERT INTO workflows_teamworkflowsconfig
                        (team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                         email_sending_suspension_reason, ses_tenant_sending_status, email_sending_tier)
                     VALUES ($1, $2, 'off', '', '', 0)`,
                    [team.id, teamCaptures],
                    'test-set-engagement-capture'
                )
                const hogFlow = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder().withTeamId(team.id).build()
                )
                const integration = await insertIntegration(hub.postgres, team.id, {
                    kind: 'email',
                    config: {
                        email: 'sender@posthog-test.com',
                        name: 'Sender',
                        domain: 'posthog-test.com',
                        verified: true,
                        provider: 'ses',
                    },
                })
                const emailService = api['hogExecutorAsync']['deps'].emailService
                const ses = await startFakeSes({
                    [hub.SES_TRACKED_CONFIGURATION_SET]: { tracking: true },
                    [hub.SES_UNTRACKED_CONFIGURATION_SET]: { tracking: false },
                })
                const ownTransport = emailService.sesTransport
                emailService.sesTransport = sesTransportFor(ses)
                const invocation = createExampleInvocation({ id: hogFlow.id, team_id: team.id })
                invocation.state.globals.event.distinct_id = 'user-1'
                if (transactional) {
                    invocation.state.globals.event.event = TRANSACTIONAL_EMAIL_EVENT
                }
                if (captureEngagement !== undefined) {
                    invocation.state.send = { tracking: { captureEngagement } }
                }
                invocation.queueParameters = {
                    type: 'email',
                    to: { email: 'user@example.com', name: 'User' },
                    from: { integrationId: integration.id },
                    subject: 'Reset your password',
                    text: 'Hi',
                    html: '<p>Hi</p>',
                }

                const result = await emailService.executeSendEmail(invocation).finally(async () => {
                    emailService.sesTransport = ownTransport
                    await ses.close()
                })
                expect(result.error).toBeUndefined()
                const [{ headers, tags }] = ses.sent
                expect(headers[TRACKING_CODE_HEADER_NAME]).toEqual(expect.any(String))
                mockInternalFetch.mockClear()
                return {
                    hogFlowId: hogFlow.id,
                    headerCode: headers[TRACKING_CODE_HEADER_NAME],
                    tags: Object.fromEntries(Object.entries(tags).map(([name, value]) => [name, [value]])),
                }
            }

            it.each([
                { captureEngagement: true, teamCaptures: true, captured: 1 },
                { captureEngagement: undefined, teamCaptures: true, captured: 1 },
                { captureEngagement: false, teamCaptures: true, captured: 0 },
                { captureEngagement: true, teamCaptures: false, captured: 0 },
            ])(
                "captures the bounce of a sent email by the send's choice $captureEngagement and the team switch $teamCaptures",
                async ({ captureEngagement, teamCaptures, captured }) => {
                    const { hogFlowId, headerCode } = await sendEmail({ teamCaptures, captureEngagement })

                    await recordBounce({ functionId: hogFlowId, headerCode })

                    const capturedEvents = mockInternalFetch.mock.calls.map(
                        ([, options]) => sentInternalEvent(options).event
                    )
                    expect(capturedEvents.filter((event) => event === '$workflows_email_bounced')).toHaveLength(
                        captured
                    )
                }
            )

            it.each([
                ['a transactional email', true],
                ['an email from a workflow step', false],
            ])(
                'marks the delivery of %s as transactional only for a transactional send',
                async (_name, transactional) => {
                    const { headerCode, tags } = await sendEmail({ teamCaptures: true, transactional })

                    const res = await postEnvelope({
                        Type: 'Notification',
                        MessageId: new UUIDT().toString(),
                        TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-events',
                        Message: JSON.stringify({
                            eventType: 'Delivery',
                            mail: {
                                timestamp: '2024-01-01T00:00:00.000Z',
                                source: 'sender@posthog-test.com',
                                messageId: 'ses-message-id',
                                destination: ['user@example.com'],
                                headers: [{ name: TRACKING_CODE_HEADER_NAME, value: headerCode }],
                                tags,
                            },
                            delivery: { timestamp: '2024-01-01T00:05:00.000Z', recipients: ['user@example.com'] },
                        }),
                    })
                    expect(res.status).toBe(200)
                    await consumer.processBatch(queuedSesNotifications())

                    const captured = mockInternalFetch.mock.calls.map(([, options]) => sentInternalEvent(options))
                    expect(captured.map((event) => [event.event, event.timestamp])).toEqual([
                        ['$workflows_email_delivered', '2024-01-01T00:05:00.000Z'],
                    ])
                    expect(captured[0].properties.$email_transactional).toEqual(transactional ? true : undefined)
                }
            )

            it('captures the bounce event with the send it came from', async () => {
                captureEngagementSpy.mockResolvedValue(true)
                const hogFlow = await insertHogFlow(hub.postgres, {
                    ...new FixtureHogFlowBuilder().withTeamId(team.id).build(),
                    version: 5,
                })

                await recordBounce({ functionId: hogFlow.id, workflowVersion: 2, distinctId: 'user-1' })

                await waitForExpect(() => {
                    const captured = mockInternalFetch.mock.calls.map(([, options]) => sentInternalEvent(options))
                    expect(captured).toHaveLength(1)
                    expect(captured[0]).toMatchObject({
                        event: '$workflows_email_bounced',
                        distinct_id: 'user-1',
                        properties: {
                            $workflow_id: hogFlow.id,
                            $workflow_invocation_id: invocationId,
                            $workflow_version: 2,
                            $email_message_id: 'ses-message-id',
                        },
                    })
                })
            })

            it('keys the log entry under parentRunId for batch-triggered runs', async () => {
                const hogFlow = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder().withTeamId(team.id).build()
                )
                const parentRunId = 'batch-run-id'

                await recordBounce({ functionId: hogFlow.id, parentRunId })

                await waitForExpect(() => {
                    const logs = mockProducerObserver.getProducedKafkaMessagesForTopic(KAFKA_LOG_ENTRIES)
                    expect(logs).toHaveLength(1)
                    expect(logs[0].value).toMatchObject({
                        log_source: 'hog_flow',
                        log_source_id: parentRunId,
                        instance_id: invocationId,
                    })
                })
            })
        })
    })

    describe('SES webhook writes to the suppression list', () => {
        // EmailSuppressionService reads its threshold from `hub.EMAIL_SUPPRESSION_*` (via CdpConfig),
        // not directly from process.env. The outer beforeEach recreates `hub` per test, so overriding
        // here doesn't leak across tests — no restore in afterEach needed. Threshold=1 keeps the test
        // to a single POST — the counter arithmetic is not what this test is guarding, the write-path
        // wiring is.
        let api: CdpApi
        let app: express.Application
        let server: Server
        let verifySignatureSpy: jest.SpyInstance
        let consumer: CdpSesWebhooksConsumer

        beforeEach(() => {
            hub.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD = 1
            hub.CDP_EMAIL_SOFT_BOUNCE_EVENT_TIME_TEAMS = String(team.id)

            api = new CdpApi(hub, createCdpConsumerDeps(hub), {
                hogQueue: createMockJobQueue(),
                hogflowQueue: createMockJobQueue(),
            })
            app = setupExpressApp()
            app.use('/', api.router())
            server = app.listen(0, () => {})
            consumer = new CdpSesWebhooksConsumer(hub, createCdpConsumerDeps(hub))

            verifySignatureSpy = jest
                .spyOn(SesWebhookHandler.prototype as any, 'verifySnsSignature')
                .mockResolvedValue(true)
        })

        afterEach(() => {
            server.close()
            verifySignatureSpy.mockRestore()
        })

        const deliver = async (envelope: Record<string, string>): Promise<supertest.Response> => {
            const res = await supertest(app)
                .post('/public/m/ses_webhook')
                .set('Content-Type', 'text/plain')
                .send(JSON.stringify(envelope))
            await consumer.processBatch(queuedSesNotifications())
            return res
        }

        const postTransientBounce = async (functionId: string, emailAddress: string): Promise<supertest.Response> => {
            const trackingCode = signer.generate({ functionId, id: 'invocation-id', teamId: team.id })
            const sesRecord = {
                eventType: 'Bounce',
                mail: {
                    timestamp: '2024-01-01T00:00:00.000Z',
                    source: 'sender@posthog.com',
                    messageId: 'ses-message-id',
                    destination: [emailAddress],
                    headers: [{ name: TRACKING_CODE_HEADER_NAME, value: trackingCode }],
                },
                bounce: {
                    bounceType: 'Transient',
                    bouncedRecipients: [
                        { emailAddress, diagnosticCode: 'smtp; 421 4.2.1 mailbox temporarily unavailable' },
                    ],
                    timestamp: '2024-01-01T00:00:00.000Z',
                },
            }
            const envelope = {
                Type: 'Notification',
                MessageId: new UUIDT().toString(),
                TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-events',
                Message: JSON.stringify(sesRecord),
                Timestamp: '2024-01-01T00:00:00.000Z',
                SignatureVersion: '1',
                Signature: 'stubbed',
                SigningCertURL: 'https://sns.us-east-1.amazonaws.com/cert.pem',
            }
            return await deliver(envelope)
        }

        const postPermanentBounce = async (functionId: string, emailAddress: string): Promise<supertest.Response> => {
            const trackingCode = signer.generate({ functionId, id: 'invocation-id', teamId: team.id })
            const sesRecord = {
                eventType: 'Bounce',
                mail: {
                    timestamp: '2024-01-01T00:00:00.000Z',
                    source: 'sender@posthog.com',
                    messageId: 'ses-message-id',
                    destination: [emailAddress],
                    headers: [{ name: TRACKING_CODE_HEADER_NAME, value: trackingCode }],
                },
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [{ emailAddress, diagnosticCode: 'smtp; 550 5.1.1 user unknown' }],
                    timestamp: '2024-01-01T00:00:00.000Z',
                },
            }
            const envelope = {
                Type: 'Notification',
                MessageId: new UUIDT().toString(),
                TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-events',
                Message: JSON.stringify(sesRecord),
                Timestamp: '2024-01-01T00:00:00.000Z',
                SignatureVersion: '1',
                Signature: 'stubbed',
                SigningCertURL: 'https://sns.us-east-1.amazonaws.com/cert.pem',
            }
            return await deliver(envelope)
        }

        const postComplaint = async (functionId: string, emailAddress: string): Promise<supertest.Response> => {
            const trackingCode = signer.generate({ functionId, id: 'invocation-id', teamId: team.id })
            const sesRecord = {
                eventType: 'Complaint',
                mail: {
                    timestamp: '2024-01-01T00:00:00.000Z',
                    source: 'sender@posthog.com',
                    messageId: 'ses-message-id',
                    destination: [emailAddress],
                    headers: [{ name: TRACKING_CODE_HEADER_NAME, value: trackingCode }],
                },
                complaint: {
                    complainedRecipients: [{ emailAddress }],
                    complaintFeedbackType: 'abuse',
                    timestamp: '2024-01-01T00:00:00.000Z',
                },
            }
            const envelope = {
                Type: 'Notification',
                MessageId: new UUIDT().toString(),
                TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-events',
                Message: JSON.stringify(sesRecord),
                Timestamp: '2024-01-01T00:00:00.000Z',
                SignatureVersion: '1',
                Signature: 'stubbed',
                SigningCertURL: 'https://sns.us-east-1.amazonaws.com/cert.pem',
            }
            return await deliver(envelope)
        }

        it('inserts a suppression row and marks it suppressed after a Transient bounce webhook', async () => {
            const hogFlow = await insertHogFlow(hub.postgres, new FixtureHogFlowBuilder().withTeamId(team.id).build())
            const email = 'transient-bouncer@example.com'

            const res = await postTransientBounce(hogFlow.id, email)
            expect(res.status).toBe(200)

            // Recording awaits the suppression write, so the row is present once the batch
            // completes — no waitForExpect needed.
            const result = await hub.postgres.query<{
                identifier: string
                source: string
                suppressed: boolean
                transient_bounce_count: number
                deleted: boolean
                last_bounce_at: string
            }>(
                PostgresUse.COMMON_READ,
                `SELECT identifier, source, suppressed, transient_bounce_count, deleted, last_bounce_at
                 FROM posthog_messagesuppression
                 WHERE team_id = $1 AND identifier = $2`,
                [team.id, email],
                'test-read-suppression'
            )
            expect(result.rows).toEqual([
                {
                    identifier: email,
                    source: 'BOUNCE',
                    suppressed: true,
                    transient_bounce_count: 1,
                    deleted: false,
                    last_bounce_at: '2024-01-01T00:00:00.000Z',
                },
            ])
        })

        it('inserts a suppressed row for a Permanent bounce webhook', async () => {
            const hogFlow = await insertHogFlow(hub.postgres, new FixtureHogFlowBuilder().withTeamId(team.id).build())
            const email = 'hard-bouncer@example.com'

            const res = await postPermanentBounce(hogFlow.id, email)
            expect(res.status).toBe(200)

            const result = await hub.postgres.query<{
                identifier: string
                source: string
                suppressed: boolean
                transient_bounce_count: number
                last_bounce_diagnostic: string | null
                deleted: boolean
            }>(
                PostgresUse.COMMON_READ,
                `SELECT identifier, source, suppressed, transient_bounce_count, last_bounce_diagnostic, deleted
                 FROM posthog_messagesuppression
                 WHERE team_id = $1 AND identifier = $2`,
                [team.id, email],
                'test-read-hard-bounce-suppression'
            )
            expect(result.rows).toEqual([
                {
                    identifier: email,
                    source: 'BOUNCE',
                    suppressed: true,
                    transient_bounce_count: 0,
                    last_bounce_diagnostic: 'smtp; 550 5.1.1 user unknown',
                    deleted: false,
                },
            ])
        })

        it('inserts a suppressed row for a Complaint webhook', async () => {
            const hogFlow = await insertHogFlow(hub.postgres, new FixtureHogFlowBuilder().withTeamId(team.id).build())
            const email = 'complainer@example.com'

            const res = await postComplaint(hogFlow.id, email)
            expect(res.status).toBe(200)

            const result = await hub.postgres.query<{
                identifier: string
                source: string
                suppressed: boolean
                transient_bounce_count: number
                deleted: boolean
            }>(
                PostgresUse.COMMON_READ,
                `SELECT identifier, source, suppressed, transient_bounce_count, deleted
                 FROM posthog_messagesuppression
                 WHERE team_id = $1 AND identifier = $2`,
                [team.id, email],
                'test-read-complaint-suppression'
            )
            expect(result.rows).toEqual([
                {
                    identifier: email,
                    source: 'COMPLAINT',
                    suppressed: true,
                    transient_bounce_count: 0,
                    deleted: false,
                },
            ])
        })

        // The webhook write and the pre-send read are covered separately. This joins them end to end:
        // a real SES envelope over the HTTP route, then the check every email step runs before sending.
        // It fails if a Permanent bounce stops marking the row, which would keep sending transactional
        // email to a dead address, or if a soft bounce or complaint starts marking it, which would drop
        // invoices and password resets for a working address.
        it.each([
            ['a transient bounce', postTransientBounce, false],
            ['a complaint', postComplaint, false],
            ['a permanent bounce', postPermanentBounce, true],
        ] as const)(
            '%s suppresses marketing email, and blocks transactional email only for a hard bounce',
            async (_label, postWebhook, blocksTransactional) => {
                const hogFlow = await insertHogFlow(
                    hub.postgres,
                    new FixtureHogFlowBuilder().withTeamId(team.id).build()
                )
                const email = 'send-decision@example.com'

                const res = await postWebhook(hogFlow.id, email)
                expect(res.status).toBe(200)

                const suppression = new EmailSuppressionService(hub.postgres, {
                    transientBounceThreshold: hub.EMAIL_SUPPRESSION_TRANSIENT_BOUNCE_THRESHOLD,
                })

                expect(await suppression.isSuppressed(team.id, email)).toBe(true)
                expect(await suppression.isSuppressed(team.id, email, { transactional: true })).toBe(
                    blocksTransactional
                )
            }
        )
    })

    describe('reconciling email deliveries from SES notices', () => {
        const CYCLOTRON_URL = 'postgres://posthog:posthog@localhost:5432/test_cyclotron_node'
        const SCHEMA = `email_tracking_reconcile_test_${new UUIDT().toString().replace(/-/g, '')}`
        const TOPIC = 'arn:aws:sns:us-east-1:123456789012:ses-events'
        const poolOn = (schema: string): Pool =>
            new Pool({
                connectionString: `${CYCLOTRON_URL}?options=${encodeURIComponent(`-c search_path=${schema}`)}`,
                connectionTimeoutMillis: 1_000,
            })
        const allowedTopics = process.env.SES_ALLOWED_SNS_TOPIC_ARNS
        let cyclotron: Pool
        let pools: Pool[] = []

        beforeAll(async () => {
            cyclotron = poolOn(SCHEMA)
            await cyclotron.query(`CREATE SCHEMA ${SCHEMA}`)
            for (const table of ['cyclotron_jobs', 'cyclotron_idempotency_keys']) {
                await cyclotron.query(`CREATE TABLE ${table} (LIKE public.${table} INCLUDING ALL)`)
            }
            await cyclotron.query(
                readFileSync(
                    join(
                        __dirname,
                        '../../../../../rust/cyclotron-node-migrations/20261204000001_add_email_deliveries.sql'
                    ),
                    'utf8'
                )
            )
        })

        afterEach(async () => {
            await Promise.all(pools.map((pool) => pool.end()))
            pools = []
            if (allowedTopics === undefined) {
                delete process.env.SES_ALLOWED_SNS_TOPIC_ARNS
            } else {
                process.env.SES_ALLOWED_SNS_TOPIC_ARNS = allowedTopics
            }
        })

        afterAll(async () => {
            await cyclotron.query(`DROP SCHEMA ${SCHEMA} CASCADE`)
            await cyclotron.end()
        })

        const deliveryOn = (schema: string): MessageDelivery => {
            const pool = poolOn(schema)
            pools.push(pool)
            return new MessageDelivery({ pool })
        }

        const trackingWith = (
            reconciler: MessageDelivery | null,
            topics = TOPIC
        ): { tracking: EmailTrackingService; suppression: EmailSuppressionService } => {
            process.env.SES_ALLOWED_SNS_TOPIC_ARNS = topics
            const services = createCdpCoreServices(hub, createCdpConsumerDeps(hub))
            const tracking = new EmailTrackingService(
                services.hogFunctionManager,
                services.hogFlowManager,
                services.hogFunctionMonitoringService,
                services.capturedEventsService,
                services.teamWorkflowsConfigService,
                signer,
                services.emailSuppressionService,
                services.emailStatusService,
                services.redis,
                services.outputs,
                reconciler
            )
            return { tracking, suppression: services.emailSuppressionService }
        }

        const unknownDelivery = async (): Promise<{ messageId: string; attemptToken: string }> => {
            const messageId = new UUIDT().toString()
            await deliveryOn(SCHEMA).deliverOnce({ messageId, teamId: team.id, job: null }, () =>
                Promise.resolve({ kind: 'unknown', message: 'SES did not answer' })
            )
            const { rows } = await cyclotron.query<{ attempt_token: string }>(
                'SELECT attempt_token FROM cyclotron_email_deliveries WHERE message_id = $1',
                [messageId]
            )
            return { messageId, attemptToken: rows[0].attempt_token }
        }

        const stateOf = async (messageId: string): Promise<string> =>
            (
                await cyclotron.query<{ state: string }>(
                    'SELECT state FROM cyclotron_email_deliveries WHERE message_id = $1',
                    [messageId]
                )
            ).rows[0].state

        const noticesCounted = async (outcome?: string, eventType?: string): Promise<number> =>
            (await register.getSingleMetric('cdp_email_delivery_reconcile_total')!.get()).values
                .filter(({ labels }) => outcome === undefined || labels.outcome === outcome)
                .filter(({ labels }) => eventType === undefined || labels.event_type === eventType)
                .reduce((sum, { value }) => sum + value, 0)

        const DETAILS: Record<string, Record<string, unknown>> = {
            Send: {},
            Delivery: { delivery: { timestamp: '2024-01-01T00:00:01.000Z', recipients: ['user@example.com'] } },
            Bounce: {
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [{ emailAddress: 'user@example.com' }],
                    timestamp: '2024-01-01T00:00:01.000Z',
                },
            },
            Open: { open: { timestamp: '2024-01-01T00:00:01.000Z' } },
            Click: { click: { link: 'https://example.com', timestamp: '2024-01-01T00:00:01.000Z' } },
            Complaint: {
                complaint: {
                    complainedRecipients: [{ emailAddress: 'user@example.com' }],
                    timestamp: '2024-01-01T00:00:01.000Z',
                },
            },
            Reject: { reject: { reason: 'Bad content' } },
            RenderingFailure: { renderingFailure: { errorMessage: 'missing variable' } },
            DeliveryDelay: {},
        }

        type Notification = {
            eventType: string
            tags: Record<string, string[]>
            timestamp?: string
            sesMessageId?: string
            code?: 'signed' | 'unsigned'
            isTest?: boolean
            reconcileDeadline?: AbortSignal
        }

        const record = (
            service: EmailTrackingService,
            {
                eventType,
                tags,
                timestamp = new Date().toISOString(),
                sesMessageId = 'ses-message-1',
                code = 'signed',
                isTest = false,
                reconcileDeadline = AbortSignal.timeout(10_000),
            }: Notification
        ): Promise<unknown> => {
            const invocation = { functionId: new UUIDT().toString(), id: new UUIDT().toString(), teamId: team.id }
            const envelope = {
                Type: 'Notification',
                MessageId: new UUIDT().toString(),
                TopicArn: TOPIC,
                Message: JSON.stringify({
                    eventType,
                    mail: {
                        timestamp,
                        source: 'sender@posthog.com',
                        messageId: sesMessageId,
                        destination: ['user@example.com'],
                        headers:
                            code === 'signed'
                                ? [{ name: TRACKING_CODE_HEADER_NAME, value: signer.generate(invocation, isTest) }]
                                : [],
                        tags: code === 'signed' ? tags : { ...tags, ph_id: [signer.generateShort(invocation)] },
                    },
                    ...DETAILS[eventType],
                }),
                Timestamp: '2024-01-01T00:00:00.000Z',
                SignatureVersion: '1',
                Signature: 'stubbed',
                SigningCertURL: 'https://sns.us-east-1.amazonaws.com/cert.pem',
            } as SnsEnvelope
            return service.recordQueuedSesNotification(envelope, reconcileDeadline)
        }

        type Ids = { messageId: string; attemptToken: string }
        const tagged = ({ messageId, attemptToken }: Ids): Record<string, string[]> => ({
            ph_msg: [new UUIDT().toString()],
            ph_dlv: [messageId],
            ph_tok: [attemptToken],
        })

        it.each([
            ['Send', false],
            ['Delivery', false],
            ['Bounce', false],
            ['Send', true],
        ])('marks the attempt a trusted %s names as sent, test send %s', async (eventType, isTest) => {
            const { messageId, attemptToken } = await unknownDelivery()
            const reconciled = await noticesCounted('reconciled', eventType)

            await record(trackingWith(deliveryOn(SCHEMA)).tracking, {
                eventType,
                tags: tagged({ messageId, attemptToken }),
                isTest,
            })

            expect(await stateOf(messageId)).toBe('sent')
            expect(await noticesCounted('reconciled', eventType)).toBe(reconciled + 1)
        })

        it.each<[string, (ids: Ids) => Notification, string]>([
            ...['Open', 'Click', 'Complaint', 'Reject', 'RenderingFailure', 'DeliveryDelay'].map(
                (eventType): [string, (ids: Ids) => Notification, string] => [
                    `a ${eventType}`,
                    (ids) => ({ eventType, tags: tagged(ids) }),
                    TOPIC,
                ]
            ),
            [
                'a Send without an attempt token',
                ({ messageId }) => ({ eventType: 'Send', tags: { ph_dlv: [messageId] } }),
                TOPIC,
            ],
            [
                'a Send with two attempt tokens',
                (ids) => ({
                    eventType: 'Send',
                    tags: { ...tagged(ids), ph_tok: [ids.attemptToken, new UUIDT().toString()] },
                }),
                TOPIC,
            ],
            [
                'a Send with an attempt token that is not a UUID',
                (ids) => ({ eventType: 'Send', tags: { ...tagged(ids), ph_tok: ['not-a-uuid'] } }),
                TOPIC,
            ],
            [
                'a Send with a delivery key that is not a UUID',
                (ids) => ({ eventType: 'Send', tags: { ...tagged(ids), ph_dlv: ['not-a-uuid'] } }),
                TOPIC,
            ],
            [
                'a Send with a mail timestamp without a time',
                (ids) => ({ eventType: 'Send', tags: tagged(ids), timestamp: '2024-01-01' }),
                TOPIC,
            ],
            [
                'a Send with a mail timestamp on a day that does not exist',
                (ids) => ({ eventType: 'Send', tags: tagged(ids), timestamp: '2024-02-30T00:00:00.000Z' }),
                TOPIC,
            ],
            [
                'a Send with a blank provider message id',
                (ids) => ({ eventType: 'Send', tags: tagged(ids), sesMessageId: '  ' }),
                TOPIC,
            ],
            [
                'a Send with an unsigned tracking code',
                (ids) => ({ eventType: 'Send', tags: tagged(ids), code: 'unsigned' }),
                TOPIC,
            ],
            ['a Send when no SNS topic is trusted', (ids) => ({ eventType: 'Send', tags: tagged(ids) }), ''],
        ])('leaves the delivery unknown and reconciles nothing for %s', async (_, notification, topics) => {
            const ids = await unknownDelivery()
            const counted = await noticesCounted()

            await record(trackingWith(deliveryOn(SCHEMA), topics).tracking, notification(ids))

            expect(await stateOf(ids.messageId)).toBe('unknown')
            expect(await noticesCounted()).toBe(counted)
        })

        it('skips reconciling once the batch deadline has passed, and still records the hard bounce', async () => {
            const { messageId, attemptToken } = await unknownDelivery()
            const { tracking, suppression } = trackingWith(deliveryOn(SCHEMA))
            const skipped = await noticesCounted('skipped', 'Bounce')

            const recording = await record(tracking, {
                eventType: 'Bounce',
                tags: tagged({ messageId, attemptToken }),
                reconcileDeadline: AbortSignal.abort(),
            })

            expect(recording).toMatchObject({ outcome: 'recorded' })
            expect(await stateOf(messageId)).toBe('unknown')
            expect(await noticesCounted('skipped', 'Bounce')).toBe(skipped + 1)
            expect(await suppression.isSuppressed(team.id, 'user@example.com')).toBe(true)
        })

        it('still records a hard bounce when the delivery database fails', async () => {
            const { tracking, suppression } = trackingWith(deliveryOn(`missing_${SCHEMA}`))
            const failures = await noticesCounted('error', 'Bounce')

            const recording = await record(tracking, {
                eventType: 'Bounce',
                tags: { ph_dlv: [new UUIDT().toString()], ph_tok: [new UUIDT().toString()] },
            })

            expect(recording).toMatchObject({ outcome: 'recorded' })
            expect(await noticesCounted('error', 'Bounce')).toBe(failures + 1)
            expect(await suppression.isSuppressed(team.id, 'user@example.com')).toBe(true)
        })
    })

    describe('resolveEmailEngagementDistinctId', () => {
        const buildInvocation = (
            globals: Partial<NonNullable<CyclotronJobInvocationHogFunction['state']['globals']>>
        ): CyclotronJobInvocationHogFunction =>
            ({
                state: { globals: globals as any },
            }) as CyclotronJobInvocationHogFunction

        it.each([
            {
                name: 'uses event.distinct_id (native for event-triggered; backfilled by the worker for batch)',
                globals: { event: { distinct_id: 'user-from-event' } },
                expected: 'user-from-event',
            },
            {
                // Empty event.distinct_id means no distinct_id resolved upstream; we must NOT derive
                // one from globals.person — person.id is the uuid (phantom person) and person.distinct_id
                // is the same source already folded into event.distinct_id.
                name: 'ignores globals.person and returns undefined when event.distinct_id is empty',
                globals: { event: { distinct_id: '' }, person: { id: 'person-uuid', distinct_id: 'person-distinct' } },
                expected: undefined,
            },
            {
                name: 'returns undefined when there is no event',
                globals: {},
                expected: undefined,
            },
        ])('$name', ({ globals, expected }) => {
            expect(resolveEmailEngagementDistinctId(buildInvocation(globals as any))).toBe(expected)
        })
    })

    describe('METRIC_NAME_TO_EVENT_NAME allowlist', () => {
        it('maps every email metric we want to surface and excludes internal ones', () => {
            // Adding entries here changes the set of events customers can build insights on top of —
            // treat as a public-API change. Removing entries leaves customers with broken insights.
            expect(METRIC_NAME_TO_EVENT_NAME).toEqual({
                email_sent: '$workflows_email_sent',
                email_failed: '$workflows_email_failed',
                email_delivered: '$workflows_email_delivered',
                email_opened: '$workflows_email_opened',
                email_link_clicked: '$workflows_email_link_clicked',
                email_bounced: '$workflows_email_bounced',
                email_blocked: '$workflows_email_blocked',
            })
        })
    })
})
