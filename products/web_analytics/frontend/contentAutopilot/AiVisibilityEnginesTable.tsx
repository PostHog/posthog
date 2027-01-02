import { IconInfo } from '@posthog/icons'
import {
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Skeleton,
    Switch,
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableHeader,
    TableRow,
    Text,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import type { AEOEngineSettingApi, CheckFrequencyEnumApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { ContentAutopilotEngineLabel } from './ContentAutopilotEngineLabel'
import { ENGINE_DESCRIPTIONS, engineLabel } from './utils'

export const ENGINES_DISCLAIMER =
    "Each engine that's on gets the full text of your prompts to answer them. Proxy engines also send it to a third-party data provider that collects the answer. Don't include personal data. AI data processing must be on for your organization to use any engine."

const ACCESS_TOOLTIP =
    'Proxy means we use a third party to collect the answer instead of going directly to the model provider.'

export const AiVisibilityEnginesTable = ({
    engines,
    loading,
    frequencyOptions,
    frequencyTooltip,
    noSearchNote,
    disabledReason,
    onChange,
}: {
    engines: AEOEngineSettingApi[]
    loading: boolean
    frequencyOptions: { value: CheckFrequencyEnumApi; label: string }[]
    frequencyTooltip: string
    noSearchNote: string
    disabledReason: (setting: AEOEngineSettingApi) => string | undefined
    onChange: (engine: string, update: Partial<Pick<AEOEngineSettingApi, 'enabled' | 'frequency'>>) => void
}): JSX.Element => (
    <div className="flex flex-col gap-2">
        <Table fullWidth>
            <TableHeader>
                <TableRow>
                    <TableHead expand>Engine</TableHead>
                    <TableHead>
                        <span className="inline-flex items-center gap-1">
                            Access
                            <Tooltip>
                                <TooltipTrigger delay={0} render={<span aria-label="About access" />}>
                                    <IconInfo />
                                </TooltipTrigger>
                                <TooltipContent className="max-w-80">{ACCESS_TOOLTIP}</TooltipContent>
                            </Tooltip>
                        </span>
                    </TableHead>
                    <TableHead>Enabled</TableHead>
                    <TableHead>
                        <span className="inline-flex items-center gap-1">
                            How often
                            <Tooltip>
                                <TooltipTrigger delay={0} render={<span aria-label="About how often" />}>
                                    <IconInfo />
                                </TooltipTrigger>
                                <TooltipContent className="max-w-80">{frequencyTooltip}</TooltipContent>
                            </Tooltip>
                        </span>
                    </TableHead>
                </TableRow>
            </TableHeader>
            <TableBody>
                {loading && engines.length === 0
                    ? [0, 1, 2].map((row) => (
                          <TableRow key={row}>
                              <TableCell colSpan={4}>
                                  <Skeleton className="h-5 w-full" />
                              </TableCell>
                          </TableRow>
                      ))
                    : engines.map((setting) => (
                          <TableRow key={setting.engine}>
                              <TableCell>
                                  <div className="flex flex-col">
                                      <Text size="xs" render={<span className="font-semibold" />}>
                                          <ContentAutopilotEngineLabel engine={setting.engine} />
                                      </Text>
                                      {ENGINE_DESCRIPTIONS[setting.engine] || setting.mode === 'no_search' ? (
                                          <Text size="xs" variant="muted" render={<span />}>
                                              {ENGINE_DESCRIPTIONS[setting.engine] ?? noSearchNote}
                                          </Text>
                                      ) : null}
                                  </div>
                              </TableCell>
                              <TableCell>
                                  <Text size="xs" render={<span className="whitespace-nowrap" />}>
                                      {setting.notice ? 'Proxy' : 'Direct'}
                                  </Text>
                              </TableCell>
                              <TableCell>
                                  <Switch
                                      aria-label={`${engineLabel(setting.engine)} enabled`}
                                      checked={setting.enabled && setting.available}
                                      onCheckedChange={(enabled) => onChange(setting.engine, { enabled })}
                                      disabledReason={disabledReason(setting)}
                                      data-attr="ai-visibility-engine-enabled"
                                  />
                              </TableCell>
                              <TableCell>
                                  <Select<CheckFrequencyEnumApi>
                                      value={setting.frequency}
                                      onValueChange={(frequency) =>
                                          frequency && onChange(setting.engine, { frequency })
                                      }
                                  >
                                      <SelectTrigger
                                          aria-label={`How often ${engineLabel(setting.engine)} checks prompts`}
                                          className="min-w-36"
                                          disabledReason={disabledReason(setting)}
                                          data-attr="ai-visibility-engine-frequency"
                                      >
                                          <SelectValue>
                                              {(value: CheckFrequencyEnumApi | null) =>
                                                  frequencyOptions.find((option) => option.value === value)?.label
                                              }
                                          </SelectValue>
                                      </SelectTrigger>
                                      <SelectContent>
                                          {frequencyOptions.map((option) => (
                                              <SelectItem key={option.value} value={option.value}>
                                                  {option.label}
                                              </SelectItem>
                                          ))}
                                      </SelectContent>
                                  </Select>
                              </TableCell>
                          </TableRow>
                      ))}
            </TableBody>
        </Table>
        <Text size="xs" variant="muted" render={<p className="px-4" />} data-attr="ai-visibility-engines-disclaimer">
            {ENGINES_DISCLAIMER}
        </Text>
    </div>
)
