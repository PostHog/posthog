import { IconInfo, IconX } from '@posthog/icons'
import {
    Badge,
    Button,
    Card,
    CardAction,
    CardContent,
    CardHeader,
    CardTitle,
    Field,
    FieldDescription,
    FieldLabel,
    ItemContent,
    ItemDescription,
    ItemRadio,
    ItemTitle,
    Popover,
    PopoverContent,
    PopoverTrigger,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Separator,
    Skeleton,
    Slider,
    Text,
    Textarea,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { idleTimeoutOptions } from './notebookKernelInfoLogic'
import {
    FREE_PRICE_TOOLTIP,
    PRICE_TOOLTIP,
    formatCores,
    NotebookKernelInfoState,
    formatMemory,
} from './notebookKernelInfoState'
import { SandboxHourlyPrice } from './SandboxHourlyPrice'

const BUSY_REASON = 'Another kernel action is running'
const STATUS_BADGE_VARIANT = {
    danger: 'destructive',
    default: 'default',
    success: 'success',
    warning: 'warning',
} as const

const sliderValue = (value: number | readonly number[]): number => (Array.isArray(value) ? value[0] : (value as number))

function QuillKernelInfoDetails({ state }: { state: NotebookKernelInfoState }): JSX.Element | null {
    const { kernelInfo } = state.values
    if (!kernelInfo || !state.values.hasKernelInfoDetails) {
        return null
    }
    return (
        <Popover>
            <PopoverTrigger render={<Button size="icon-sm" aria-label="Kernel details" tooltip="Kernel details" />}>
                <IconInfo />
            </PopoverTrigger>
            <PopoverContent className="flex flex-col gap-1 text-xs">
                <Text size="xs" render={<p className="m-0" />}>
                    CPU and RAM are reservations. Usage can burst above the configured values.
                </Text>
                {kernelInfo.kernel_id ? <span>Kernel ID: {kernelInfo.kernel_id}</span> : null}
                {kernelInfo.kernel_pid ? <span>Kernel PID: {kernelInfo.kernel_pid}</span> : null}
                {kernelInfo.sandbox_id ? <span>Sandbox: {kernelInfo.sandbox_id}</span> : null}
                {kernelInfo.last_used_at ? <span>Last used: {kernelInfo.last_used_at}</span> : null}
            </PopoverContent>
        </Popover>
    )
}

function QuillKernelBadges({ state }: { state: NotebookKernelInfoState }): JSX.Element | null {
    const { kernelInfo, statusInfo } = state.values
    if (!kernelInfo) {
        return null
    }
    const showSize = !state.values.isDockerKernel
    return (
        <div className="flex flex-wrap items-center gap-1">
            {statusInfo ? <Badge variant={STATUS_BADGE_VARIANT[statusInfo.tone]}>{statusInfo.label}</Badge> : null}
            <Badge>{kernelInfo.backend === 'modal' ? 'Modal' : 'Local - Docker'}</Badge>
            {kernelInfo.cpu_cores && showSize ? <Badge>{formatCores(kernelInfo.cpu_cores)}</Badge> : null}
            {kernelInfo.memory_gb && showSize ? <Badge>{formatMemory(kernelInfo.memory_gb)} RAM</Badge> : null}
            {kernelInfo.disk_size_gb && showSize ? <Badge>{kernelInfo.disk_size_gb} GB disk</Badge> : null}
        </div>
    )
}

function QuillKernelPresets({ state }: { state: NotebookKernelInfoState }): JSX.Element | null {
    const { computePresets, selectedPresetKey, isSandboxComputeFree } = state.values
    if (!computePresets.length) {
        return null
    }
    return (
        <Field>
            <FieldLabel>Presets</FieldLabel>
            <div role="radiogroup" aria-label="Presets" className="flex flex-col gap-px">
                {computePresets.map((preset) => (
                    <ItemRadio
                        key={preset.key}
                        size="sm"
                        aria-checked={selectedPresetKey === preset.key}
                        onClick={() => state.actions.applyComputePreset(preset)}
                        data-attr="notebook-kernel-compute-preset"
                    >
                        <ItemContent variant="menuItem" className="min-w-0">
                            <ItemTitle className="flex w-full items-center justify-between gap-2">
                                <span className="truncate">{preset.name}</span>
                                <SandboxHourlyPrice value={preset.hourly_price} isFree={isSandboxComputeFree} quill />
                            </ItemTitle>
                            <ItemDescription>
                                {formatCores(preset.cpu_cores)} / {formatMemory(preset.memory_gb)}
                                {preset.description ? `. ${preset.description}` : null}
                            </ItemDescription>
                        </ItemContent>
                    </ItemRadio>
                ))}
            </div>
        </Field>
    )
}

function QuillKernelSizeSlider({
    label,
    valueLabel,
    index,
    options,
    onChange,
}: {
    label: string
    valueLabel: string | null
    index: number
    options: number[]
    onChange: (value: number) => void
}): JSX.Element {
    return (
        <Field>
            <div className="flex items-center justify-between gap-2">
                <FieldLabel>{label}</FieldLabel>
                <Text size="xs" weight="medium" render={<span translate="no" />}>
                    {valueLabel}
                </Text>
            </div>
            <Slider
                aria-label={label}
                value={index}
                min={0}
                max={options.length - 1}
                step={1}
                onValueChange={(value) => onChange(options[sliderValue(value)])}
            />
        </Field>
    )
}

function QuillKernelCompute({ state }: { state: NotebookKernelInfoState }): JSX.Element {
    const { values, actions } = state
    if (!values.isModalKernel) {
        return (
            <Text size="xs" variant="muted" render={<p className="m-0" />}>
                Using docker-based local kernel. Can't update compute profile.
            </Text>
        )
    }
    return (
        <div className="flex flex-col gap-3">
            <QuillKernelPresets state={state} />
            <QuillKernelSizeSlider
                label="CPU"
                valueLabel={values.selectedCpu != null ? formatCores(values.selectedCpu) : null}
                index={values.cpuIndex}
                options={values.cpuOptions}
                onChange={actions.setCpuCores}
            />
            <QuillKernelSizeSlider
                label="RAM"
                valueLabel={values.selectedMemory != null ? formatMemory(values.selectedMemory) : null}
                index={values.memoryIndex}
                options={values.memoryOptions}
                onChange={actions.setMemoryGb}
            />
            <Field>
                <FieldLabel>Shut down after</FieldLabel>
                <Select<number>
                    items={idleTimeoutOptions}
                    value={values.idleTimeoutSeconds}
                    onValueChange={(value) => value != null && actions.setIdleTimeoutSeconds(value)}
                >
                    <SelectTrigger aria-label="Shut down after">
                        <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                        {idleTimeoutOptions.map((option) => (
                            <SelectItem key={option.value} value={option.value}>
                                {option.label}
                            </SelectItem>
                        ))}
                    </SelectContent>
                </Select>
                <FieldDescription>
                    The kernel stops this long after it starts, even if you're still using it. A change applies the next
                    time the kernel starts.
                </FieldDescription>
            </Field>
        </div>
    )
}

function QuillKernelLifecycleActions({ state }: { state: NotebookKernelInfoState }): JSX.Element {
    const { values, actions } = state
    const { actionInFlight, hasActionInFlight, isRunning } = values
    return (
        <div className="flex flex-wrap gap-2">
            <Button
                variant="primary"
                onClick={() => actions.startOrRestartKernel()}
                loading={values.startActionInFlight}
                disabledReason={
                    values.computeBlockedReason ??
                    (hasActionInFlight && !values.startActionInFlight ? BUSY_REASON : undefined)
                }
            >
                {values.startActionLabel}
            </Button>
            <Button
                variant="outline"
                onClick={() => actions.stopKernel()}
                loading={actionInFlight.stop}
                disabledReason={
                    !isRunning
                        ? 'Kernel is not running'
                        : hasActionInFlight && !actionInFlight.stop
                          ? BUSY_REASON
                          : undefined
                }
            >
                Stop
            </Button>
            {values.isModalKernel && values.hasConfigChanges ? (
                <Button
                    variant="outline"
                    onClick={() => actions.resetConfigToKernel()}
                    disabledReason={hasActionInFlight ? BUSY_REASON : undefined}
                >
                    Discard changes
                </Button>
            ) : null}
        </div>
    )
}

function QuillKernelOutput({ state }: { state: NotebookKernelInfoState }): JSX.Element | null {
    const { executionResult } = state.values
    if (!executionResult) {
        return null
    }
    const block = 'm-0 whitespace-pre-wrap rounded-md border border-border bg-muted p-2 font-mono text-xs'
    return (
        <div className="flex flex-col gap-2 text-xs">
            {executionResult.stdout ? <pre className={block}>{executionResult.stdout}</pre> : null}
            {executionResult.stderr ? (
                <pre className={`${block} text-destructive-foreground`}>{executionResult.stderr}</pre>
            ) : null}
            {executionResult.result ? (
                <pre className={block}>{JSON.stringify(executionResult.result, null, 2)}</pre>
            ) : null}
            {executionResult.error_name ? (
                <Text size="xs" variant="destructive" render={<p className="m-0" />}>
                    Error: {executionResult.error_name}
                </Text>
            ) : null}
            {executionResult.traceback?.length ? (
                <pre className={`${block} text-destructive-foreground`}>{executionResult.traceback.join('\n')}</pre>
            ) : null}
        </div>
    )
}

function QuillKernelExecute({ state }: { state: NotebookKernelInfoState }): JSX.Element {
    const { values, actions } = state
    const { code, actionInFlight, hasActionInFlight } = values
    return (
        <div className="flex flex-col gap-2">
            <Field>
                <FieldLabel htmlFor="notebook-kernel-execute-code">Execute code</FieldLabel>
                <Textarea
                    id="notebook-kernel-execute-code"
                    value={code}
                    onChange={(event) => actions.setCode(event.target.value)}
                    placeholder="Enter Python code"
                    className="font-mono text-xs"
                    rows={4}
                />
            </Field>
            <div className="flex flex-wrap gap-2">
                <Button
                    variant="primary"
                    onClick={() => actions.executeKernel(code)}
                    loading={actionInFlight.execute}
                    disabledReason={
                        !code.trim()
                            ? 'Enter code to execute'
                            : hasActionInFlight && !actionInFlight.execute
                              ? BUSY_REASON
                              : undefined
                    }
                >
                    Execute
                </Button>
                {values.executionResult ? (
                    <Button variant="outline" onClick={() => actions.clearExecution()}>
                        Clear output
                    </Button>
                ) : null}
            </div>
            <QuillKernelOutput state={state} />
        </div>
    )
}

function QuillKernelInfoBody({ state }: { state: NotebookKernelInfoState }): JSX.Element {
    const { values } = state
    const { kernelInfo, selectedHourlyPrice, isSandboxComputeFree } = values

    if (values.showLoadingState) {
        return (
            <div className="flex flex-col gap-2" aria-busy="true" aria-label="Loading kernel status">
                <Skeleton className="h-5 w-2/3" />
                <Skeleton className="h-4 w-full" />
                <Skeleton className="h-4 w-5/6" />
            </div>
        )
    }

    if (!kernelInfo) {
        return (
            <Text size="xs" variant="muted" render={<p className="m-0" />}>
                Kernel status is unavailable.
            </Text>
        )
    }

    return (
        <div className="flex flex-col gap-3">
            <QuillKernelBadges state={state} />
            {values.isModalKernel && selectedHourlyPrice != null ? (
                <div className="flex items-center justify-between gap-2">
                    <Text size="xs" variant="muted" weight="medium" render={<span />}>
                        Sandbox price
                    </Text>
                    <Tooltip>
                        <TooltipTrigger render={<Text size="xs" weight="medium" render={<span />} />}>
                            <SandboxHourlyPrice value={selectedHourlyPrice} isFree={isSandboxComputeFree} quill />
                        </TooltipTrigger>
                        <TooltipContent>{isSandboxComputeFree ? FREE_PRICE_TOOLTIP : PRICE_TOOLTIP}</TooltipContent>
                    </Tooltip>
                </div>
            ) : null}
            {values.computeOptionsFailed ? (
                <Text size="xs" variant="destructive" render={<p className="m-0" />}>
                    Couldn't load compute rates, so this sandbox can't be sized or started. Refresh to try again.
                </Text>
            ) : null}
            {kernelInfo.last_error ? (
                <Text size="xs" variant="destructive" render={<p className="m-0" />}>
                    Error: {kernelInfo.last_error}
                </Text>
            ) : null}
            <QuillKernelCompute state={state} />
            <QuillKernelLifecycleActions state={state} />
            <Separator />
            <QuillKernelExecute state={state} />
        </div>
    )
}

export function QuillNotebookKernelInfo({ state }: { state: NotebookKernelInfoState }): JSX.Element {
    const { actionInFlight, hasActionInFlight } = state.values

    return (
        <Card size="sm" data-quill>
            <CardHeader>
                <CardTitle className="flex items-center gap-1">
                    Kernel info
                    <QuillKernelInfoDetails state={state} />
                </CardTitle>
                <CardAction className="flex items-center gap-1">
                    <Button
                        variant="outline"
                        onClick={() => state.actions.loadKernelInfoAndComputeOptions()}
                        loading={actionInFlight.refresh}
                        disabledReason={hasActionInFlight && !actionInFlight.refresh ? BUSY_REASON : undefined}
                    >
                        Refresh
                    </Button>
                    <Button
                        size="icon"
                        aria-label="Close kernel info"
                        tooltip="Close kernel info"
                        onClick={state.closeKernelInfo}
                    >
                        <IconX />
                    </Button>
                </CardAction>
            </CardHeader>
            <CardContent>
                <QuillKernelInfoBody state={state} />
            </CardContent>
        </Card>
    )
}
