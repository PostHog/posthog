import { randomUUID } from 'crypto'

import { parseJSON } from '~/common/utils/json-parse'

import { durationMs } from '../duration'
import { Controller } from './admission'
import { Aws, AwsError } from './aws'
import { stopCard } from './host'
import { Manifest, evidenceOf, keyOf, release } from './lease'
import { CloudProfile } from './profile'
import {
    POLL_MS,
    RUN_TAG,
    hostVolumesOf,
    recordHostVolumes,
    recordedHostVolumesOf,
    settledStatus,
    stackStatus,
} from './stack'

type Resource = { type: string; id: string; madeBy?: string }

export type Receipt = {
    runId: string
    stackName: string
    checkedAt: string
    clean: boolean
    unlisted: string[]
    resources: (Resource & { state: string })[]
}

const GONE = 'gone'
const DELETE_ATTEMPTS = 2
const CLUSTER = 'AWS::RDS::DBCluster'
const RDS_CLUSTER_TAG = 'aws:rds:primaryDBClusterArn'
const STACK = 'AWS::CloudFormation::Stack'
const EC2_SNAPSHOT = 'AWS::EC2::Snapshot'
const INSTANCE = 'AWS::EC2::Instance'
const VOLUME = 'AWS::EC2::Volume'
const UNKNOWN = 'unknown'
const AWS_RESERVED_MAKER_PREFIXES: [string, string][] = [
    ['aws:backup:', 'AWS Backup'],
    ['aws:dlm:', 'Data Lifecycle Manager'],
]

const ARN_TYPES: [RegExp, string][] = [
    [/^arn:aws:cloudformation:[^:]*:[^:]*:stack\/([^/]+)\/.+$/, STACK],
    [/^arn:aws:rds:[^:]*:[^:]*:cluster:(.+)$/, CLUSTER],
    [/^arn:aws:rds:[^:]*:[^:]*:db:(.+)$/, 'AWS::RDS::DBInstance'],
    [/^arn:aws:rds:[^:]*:[^:]*:cluster-snapshot:(.+)$/, 'AWS::RDS::DBClusterSnapshot'],
    [/^arn:aws:ec2:[^:]*:[^:]*:instance\/(.+)$/, INSTANCE],
    [/^arn:aws:ec2:[^:]*:[^:]*:volume\/(.+)$/, VOLUME],
    [/^arn:aws:ec2:[^:]*:[^:]*:snapshot\/(.+)$/, EC2_SNAPSHOT],
    [/^(arn:aws:secretsmanager:.+)$/, 'AWS::SecretsManager::Secret'],
]

function resourceOfArn(arn: string): Resource {
    for (const [pattern, type] of ARN_TYPES) {
        const match = pattern.exec(arn)
        if (match) {
            return { type, id: match[1] }
        }
    }
    return { type: UNKNOWN, id: arn }
}

function makerOf(tags: { Key: string }[]): string | undefined {
    return AWS_RESERVED_MAKER_PREFIXES.find(([prefix]) => tags.some(({ Key }) => Key.startsWith(prefix)))?.[1]
}

function resourceOfTagMapping({ ResourceARN, Tags = [] }: { ResourceARN: string; Tags?: { Key: string }[] }): Resource {
    const resource = resourceOfArn(ResourceARN)
    const madeBy = resource.type === EC2_SNAPSHOT ? makerOf(Tags) : undefined
    return madeBy ? { ...resource, madeBy } : resource
}

export const leftBehind = ({ state, madeBy }: { state: string; madeBy?: string }): boolean =>
    state !== GONE && madeBy === undefined

const notFound = (error: unknown, ...codes: string[]): boolean =>
    error instanceof AwsError && codes.includes(error.code ?? '')

async function orGone<T>(
    request: Promise<unknown>,
    read: (answer: any) => T,
    ...codes: string[]
): Promise<T | typeof GONE> {
    try {
        return read(await request)
    } catch (error) {
        if (notFound(error, ...codes)) {
            return GONE
        }
        throw error
    }
}

async function stateOf(controller: Controller, { type, id }: Resource): Promise<string> {
    const { aws } = controller
    switch (type) {
        case STACK:
            return (await stackStatus(controller, id)) ?? GONE
        case CLUSTER:
            return orGone(
                aws.call(['rds', 'describe-db-clusters', '--db-cluster-identifier', id]),
                ({ DBClusters }) => DBClusters[0].Status,
                'DBClusterNotFoundFault'
            )
        case 'AWS::RDS::DBInstance':
            return orGone(
                aws.call(['rds', 'describe-db-instances', '--db-instance-identifier', id]),
                ({ DBInstances }) => DBInstances[0].DBInstanceStatus,
                'DBInstanceNotFound'
            )
        case 'AWS::RDS::DBClusterSnapshot':
            return orGone(
                aws.call(['rds', 'describe-db-cluster-snapshots', '--db-cluster-snapshot-identifier', id]),
                ({ DBClusterSnapshots }) => DBClusterSnapshots[0].Status,
                'DBClusterSnapshotNotFoundFault'
            )
        case 'AWS::RDS::DBClusterAutomatedBackup':
            return orGone(
                aws.call(['rds', 'describe-db-cluster-automated-backups', '--db-cluster-resource-id', id]),
                ({ DBClusterAutomatedBackups }) => DBClusterAutomatedBackups[0]?.Status ?? GONE,
                'DBClusterAutomatedBackupNotFoundFault'
            )
        case INSTANCE:
            return orGone(
                aws.call(['ec2', 'describe-instances', '--instance-ids', id]),
                ({ Reservations }) => {
                    const state = Reservations[0]?.Instances[0]?.State.Name ?? GONE
                    return state === 'terminated' ? GONE : state
                },
                'InvalidInstanceID.NotFound'
            )
        case VOLUME:
            return orGone(
                aws.call(['ec2', 'describe-volumes', '--volume-ids', id]),
                ({ Volumes }) => Volumes[0]?.State ?? GONE,
                'InvalidVolume.NotFound'
            )
        case 'AWS::SecretsManager::Secret':
            return orGone(
                aws.call(['secretsmanager', 'describe-secret', '--secret-id', id]),
                ({ DeletedDate }) => (DeletedDate ? GONE : 'active'),
                'ResourceNotFoundException'
            )
        default:
            return Promise.resolve(`not judged (${type})`)
    }
}

type Inventory = Map<string, Resource>

const keyOfResource = ({ type, id }: Resource): string => `${type} ${id}`

async function listInto(
    inventory: Inventory,
    failures: string[],
    source: string,
    list: () => Promise<Resource[]>
): Promise<Resource[]> {
    try {
        const found = await list()
        found.forEach((resource) => inventory.set(keyOfResource(resource), resource))
        return found
    } catch (error) {
        failures.push(`${source} (${(error as Error).message})`)
        return []
    }
}

async function discover(
    controller: Controller,
    profile: CloudProfile,
    manifest: Manifest,
    inventory: Inventory
): Promise<{ failures: string[]; tagged: Set<string> }> {
    const { aws } = controller
    const { region, account } = profile
    const failures: string[] = []
    const list = (source: string, read: () => Promise<Resource[]>): Promise<Resource[]> =>
        listInto(inventory, failures, source, read)
    await list(`the resources of stack ${manifest.stackName}`, async () => {
        const listed = await orGone(
            aws.call(['cloudformation', 'describe-stack-resources', '--stack-name', manifest.stackName]),
            ({ StackResources }) => StackResources as { ResourceType: string; PhysicalResourceId?: string }[],
            'ValidationError'
        )
        return listed === GONE
            ? []
            : listed
                  .filter(({ PhysicalResourceId }) => PhysicalResourceId)
                  .map(({ ResourceType, PhysicalResourceId }) => ({ type: ResourceType, id: PhysicalResourceId! }))
    })
    const tagged = await list(`the resources tagged ${RUN_TAG}=${manifest.runId}`, async () => {
        const { ResourceTagMappingList } = (await aws.call([
            'resourcegroupstaggingapi',
            'get-resources',
            '--tag-filters',
            `Key=${RUN_TAG},Values=${manifest.runId}`,
        ])) as { ResourceTagMappingList: { ResourceARN: string; Tags?: { Key: string }[] }[] }
        return ResourceTagMappingList.map(resourceOfTagMapping)
    })
    await discoverHostVolumes(controller, profile, manifest, inventory, list)
    for (const { id } of [...inventory.values()].filter(({ type }) => type === CLUSTER)) {
        await list(`the secret and backups of cluster ${id}`, async () => {
            const copies = await liveClusterCopiesOf(aws, id)
            return copies === GONE ? [] : copies
        })
        await list(`the secrets tagged for cluster ${id}`, () =>
            taggedSecretsOf(aws, `arn:aws:rds:${region}:${account}:cluster:${id}`)
        )
        await list(`the retained backups of cluster ${id}`, () => retainedBackupsOf(aws, id))
        await list(`the snapshots of cluster ${id}`, () => snapshotsOf(aws, id))
    }
    return { failures, tagged: new Set(tagged.map(keyOfResource)) }
}

export async function receiptsOf(evidence: ReturnType<typeof evidenceOf>, manifest: Manifest): Promise<Receipt[]> {
    const receipts: Receipt[] = []
    for (const key of (await evidence.keys(keyOf(manifest.runId, 'receipts/'))).sort()) {
        receipts.push(parseJSON(await evidence.get(key)) as Receipt)
    }
    return receipts
}

const SECRET = 'AWS::SecretsManager::Secret'
const BACKUP = 'AWS::RDS::DBClusterAutomatedBackup'

const volumeOf = (id: string): Resource => ({ type: VOLUME, id })

const hostsReadIn = new WeakMap<Inventory, Set<string>>()

async function discoverHostVolumes(
    controller: Controller,
    profile: CloudProfile,
    manifest: Manifest,
    inventory: Inventory,
    list: (source: string, read: () => Promise<Resource[]>) => Promise<Resource[]>
): Promise<void> {
    let complete = false
    const recorded = await list('the host volumes recorded for this run', async () => {
        const record = await recordedHostVolumesOf(controller, profile, manifest)
        complete = record.complete
        return record.volumes.map(volumeOf)
    })
    const hostsRead = hostsReadIn.get(inventory) ?? new Set<string>()
    hostsReadIn.set(inventory, hostsRead)
    const readNow = new Set<string>()
    const volumesOrKnown = async (id: string): Promise<string[]> => {
        try {
            const volumes = await hostVolumesOf(controller, id)
            hostsRead.add(id)
            readNow.add(id)
            return volumes
        } catch (error) {
            if ((complete || hostsRead.has(id)) && notFound(error, 'InvalidInstanceID.NotFound')) {
                return []
            }
            throw error
        }
    }
    const hosts = [...inventory.values()].filter(({ type }) => type === INSTANCE)
    const live = await list('the volumes of the run host', async () =>
        (await Promise.all(hosts.map(({ id }) => volumesOrKnown(id)))).flat().map(volumeOf)
    )
    if (hosts.length === 0 || !hosts.every(({ id }) => readNow.has(id))) {
        return
    }
    const unrecorded = live.map(({ id }) => id).filter((id) => !recorded.some((volume) => volume.id === id))
    await recordHostVolumes(controller, profile, manifest, unrecorded).catch((error: Error) =>
        controller.warn(`Could not record the volumes of the host of run ${manifest.runId}: ${error.message}`)
    )
}

async function liveClusterCopiesOf(aws: Aws, clusterId: string): Promise<Resource[] | typeof GONE> {
    const cluster = await orGone(
        aws.call(['rds', 'describe-db-clusters', '--db-cluster-identifier', clusterId]),
        ({ DBClusters }) => DBClusters[0] as { MasterUserSecret?: { SecretArn?: string }; DbClusterResourceId: string },
        'DBClusterNotFoundFault'
    )
    if (cluster === GONE) {
        return GONE
    }
    const { MasterUserSecret, DbClusterResourceId } = cluster
    return [
        ...(MasterUserSecret?.SecretArn ? [{ type: SECRET, id: MasterUserSecret.SecretArn }] : []),
        { type: BACKUP, id: DbClusterResourceId },
    ]
}

async function taggedSecretsOf(aws: Aws, clusterArn: string): Promise<Resource[]> {
    const { SecretList } = (await aws.call([
        'secretsmanager',
        'list-secrets',
        '--filters',
        `Key=tag-key,Values=${RDS_CLUSTER_TAG}`,
        `Key=tag-value,Values=${clusterArn}`,
    ])) as { SecretList: { ARN: string }[] }
    return SecretList.map(({ ARN }) => ({ type: SECRET, id: ARN }))
}

async function retainedBackupsOf(aws: Aws, clusterId: string): Promise<Resource[]> {
    const { DBClusterAutomatedBackups } = (await aws.call([
        'rds',
        'describe-db-cluster-automated-backups',
        '--filters',
        `Name=db-cluster-id,Values=${clusterId}`,
    ])) as { DBClusterAutomatedBackups: { DbClusterResourceId: string }[] }
    return DBClusterAutomatedBackups.map(({ DbClusterResourceId }) => ({ type: BACKUP, id: DbClusterResourceId }))
}

async function snapshotsOf(aws: Aws, clusterId: string): Promise<Resource[]> {
    const { DBClusterSnapshots } = (await aws.call([
        'rds',
        'describe-db-cluster-snapshots',
        '--db-cluster-identifier',
        clusterId,
    ])) as { DBClusterSnapshots: { DBClusterSnapshotIdentifier: string }[] }
    return DBClusterSnapshots.map(({ DBClusterSnapshotIdentifier }) => ({
        type: 'AWS::RDS::DBClusterSnapshot',
        id: DBClusterSnapshotIdentifier,
    }))
}

async function deleteStack(controller: Controller, profile: CloudProfile, manifest: Manifest, until: number) {
    let failed = 0
    for (;;) {
        try {
            await controller.aws.call([
                'cloudformation',
                'delete-stack',
                '--stack-name',
                manifest.stackName,
                '--role-arn',
                profile.baseline.stackServiceRole,
            ])
            if ((await settledStatus(controller, manifest.stackName, until)) !== 'DELETE_FAILED') {
                return
            }
            if (++failed === DELETE_ATTEMPTS) {
                return
            }
        } catch (error) {
            if (controller.now().getTime() >= until) {
                throw error
            }
            await controller.sleep(POLL_MS)
        }
    }
}

const TAG_ONLY_TYPES = new Set([UNKNOWN, EC2_SNAPSHOT])

function tagStateOf(resource: Resource, tagged: Set<string>): string {
    if (!tagged.has(keyOfResource(resource))) {
        return GONE
    }
    if (resource.madeBy) {
        return `made outside the run, by ${resource.madeBy}`
    }
    return resource.type === EC2_SNAPSHOT
        ? 'still tagged, with no AWS Backup or Data Lifecycle Manager tag'
        : 'still tagged, of a type teardown does not judge'
}

async function receiptOf(
    controller: Controller,
    profile: CloudProfile,
    manifest: Manifest,
    inventory: Inventory,
    lost: string[],
    { until }: { until: number }
): Promise<Receipt> {
    for (;;) {
        const { failures, tagged } = await discover(controller, profile, manifest, inventory)
        const resources: Receipt['resources'] = []
        for (const resource of inventory.values()) {
            const state = TAG_ONLY_TYPES.has(resource.type)
                ? tagStateOf(resource, tagged)
                : await stateOf(controller, resource).catch((error: Error) => `unreadable (${error.message})`)
            resources.push({ ...resource, state })
        }
        const gone = !resources.some(leftBehind)
        if ((gone && failures.length === 0) || controller.now().getTime() >= until) {
            const unlisted = [...lost, ...failures]
            return {
                runId: manifest.runId,
                stackName: manifest.stackName,
                checkedAt: controller.now().toISOString(),
                clean: gone && unlisted.length === 0,
                unlisted,
                resources,
            }
        }
        await controller.sleep(POLL_MS)
    }
}

const finishOf = (manifest: Manifest): string =>
    `Finish with: pnpm --dir nodejs exec tsx tests/scenarios/cloud/main.ts cleanup <cloud profile> ${manifest.runId}`

export async function teardown(controller: Controller, profile: CloudProfile, manifest: Manifest): Promise<boolean> {
    let receipt: Receipt
    try {
        const until = controller.now().getTime() + durationMs(profile.admission.teardownAllowance)
        const evidence = evidenceOf(controller.aws, profile.baseline.evidenceBucket)
        const inventory: Inventory = new Map(
            [
                { type: STACK, id: manifest.stackName },
                { type: CLUSTER, id: `scn-${manifest.runId}` },
            ].map((resource) => [keyOfResource(resource), resource])
        )
        const lost: string[] = []
        await stopCard(controller, profile, manifest).catch((error: Error) =>
            controller.warn(
                `The card of run ${manifest.runId} did not finish cleanly before its stack was deleted: ${error.message}`
            )
        )
        const { failures } = await discover(controller, profile, manifest, inventory)
        lost.push(...failures)
        await deleteStack(controller, profile, manifest, until).catch((error: Error) =>
            controller.warn(`Could not delete stack ${manifest.stackName}: ${error.message}`)
        )
        receipt = await receiptOf(controller, profile, manifest, inventory, lost, { until })
        await evidence.put(
            keyOf(manifest.runId, `receipts/${receipt.checkedAt}-${randomUUID()}.json`),
            JSON.stringify(receipt, null, 2)
        )
    } catch (error) {
        controller.warn(
            [
                `Could not finish tearing down run ${manifest.runId}, so its stack-delete schedules stay: ${(error as Error).message}`,
                finishOf(manifest),
            ].join('\n')
        )
        return false
    }
    const outside = receipt.resources.filter((resource) => resource.state !== GONE && resource.madeBy)
    if (outside.length > 0) {
        controller.warn(
            [
                `Teardown of run ${manifest.runId} found its tag on these, made outside the run and left to their owner:`,
                ...outside.map(({ type, id, state }) => `- ${type} ${id}: ${state}`),
            ].join('\n')
        )
    }
    if (!receipt.clean) {
        controller.warn(
            [
                `Run ${manifest.runId} left these behind, so its stack-delete schedules stay:`,
                ...receipt.resources.filter(leftBehind).map(({ type, id, state }) => `- ${type} ${id}: ${state}`),
                ...receipt.unlisted.map((source) => `- could not list ${source}`),
                finishOf(manifest),
            ].join('\n')
        )
        return false
    }
    try {
        await release(controller, manifest)
        return true
    } catch (error) {
        controller.warn(
            [
                `Run ${manifest.runId} left nothing behind, but releasing its lease failed: ${(error as Error).message}`,
                finishOf(manifest),
            ].join('\n')
        )
        return false
    }
}
