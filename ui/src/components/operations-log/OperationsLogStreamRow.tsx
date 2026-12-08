import { memo } from 'react'

import { ChevronDown } from 'lucide-react'

import { Collapsible, CollapsibleTrigger } from '@/components/ui/collapsible'
import {
  IconTooltip,
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { useTheme } from '@/contexts/ThemeContext'
import { usePluginOpsLogTemplates } from '@/hooks/usePluginOpsLogTemplates'
import { deriveChipColors } from '@/lib/chip-colors'
import { ENTRY_TYPE_ICONS } from '@/lib/ops-log-icons'
import { cn } from '@/lib/utils'
import type { Agent, Environment, OperationsLogRecord, Project } from '@/types'

import { OperationsLogEntryDetails } from './OperationsLogEntryDetails'
import { absTime, cleanDescription, relTime } from './opsLogHelpers'
import { OpsLogPerformer } from './OpsLogPerformer'
import { OPS_ROW_GRID, OPS_ROW_PAD } from './opsRowLayout'
import { parseDescription } from './parseDescription'
import { renderOpsLogLabel } from './renderOpsLogTemplate'

interface Props {
  agentMap: Map<string, Agent>
  entry: OperationsLogRecord
  environment?: Environment
  id: string
  isOpen: boolean
  onToggle: (id: string) => void
  performerDisplayNames: Map<string, string>
  project?: Project
}

export const OperationsLogStreamRow = memo(function OperationsLogStreamRow({
  agentMap,
  entry,
  environment,
  id,
  isOpen,
  onToggle,
  performerDisplayNames,
  project,
}: Props) {
  const { isDarkMode } = useTheme()
  const { templates } = usePluginOpsLogTemplates()
  const performer = entry.performed_by ?? entry.recorded_by
  const displayName = performerDisplayNames.get(performer) ?? performer
  const isDeploy = entry.entry_type === 'Deployed'
  const isRestart = entry.entry_type === 'Restarted'
  const parsed = parseDescription(entry)
  const envDisplay = environment?.name ?? entry.environment_slug
  const projectLabel = project?.name ?? entry.project_slug
  const Icon = ENTRY_TYPE_ICONS[entry.entry_type]
  let desc: string
  if (parsed.kind === 'plugin') {
    const template = templates.get(entry.plugin_slug ?? '', parsed.action)
    if (template) {
      desc = renderOpsLogLabel(template, {
        display: {
          environment: envDisplay,
          performer: displayName,
          project: projectLabel,
        },
        entry,
        payload: parsed.payload,
      })
    } else {
      desc =
        parsed.summary ??
        `${entry.plugin_slug ?? ''}${parsed.action ? ` · ${parsed.action}` : ''}`
    }
  } else {
    desc = cleanDescription(entry.description, entry.version)
  }
  const envColors = environment?.label_color
    ? deriveChipColors(environment.label_color, isDarkMode)
    : null
  const railColor = isRestart ? undefined : envColors?.border

  return (
    <Collapsible asChild open={isOpen}>
      <div
        className={cn(
          'border-b border-tertiary last:border-b-0',
          isOpen && 'bg-secondary',
        )}
        style={{
          containIntrinsicSize: 'auto 72px',
          contentVisibility: 'auto',
        }}
      >
        <CollapsibleTrigger
          aria-controls={`ops-log-details-${id}`}
          aria-expanded={isOpen}
          className={cn(
            'group grid w-full cursor-pointer items-center gap-x-3 gap-y-1 text-left transition-colors',
            OPS_ROW_PAD,
            !isOpen && 'hover:bg-secondary',
          )}
          onClick={() => onToggle(id)}
          style={{
            gridTemplateColumns: OPS_ROW_GRID,
            gridTemplateRows: desc ? 'auto auto' : 'auto',
          }}
        >
          <span
            aria-hidden
            className={cn(
              'self-stretch rounded-r-sm',
              isRestart && 'bg-danger',
              !isRestart && !railColor && 'bg-tertiary',
            )}
            style={{
              ...(railColor ? { backgroundColor: railColor } : {}),
              gridColumn: 1,
              gridRow: '1 / -1',
            }}
          />
          <span
            className={cn(
              'flex size-6.5 items-center justify-center rounded-md',
              isDeploy
                ? 'bg-success text-success'
                : isRestart
                  ? 'bg-danger text-danger'
                  : 'bg-secondary text-secondary',
            )}
            style={{ gridColumn: 2, gridRow: 1 }}
          >
            <Icon className="size-3.5" />
          </span>
          <IconTooltip label={projectLabel}>
            <span
              className="text-primary truncate text-sm font-medium"
              style={{ gridColumn: 3, gridRow: 1 }}
            >
              {projectLabel}
            </span>
          </IconTooltip>
          <span
            className="text-secondary truncate font-mono text-xs"
            style={{ gridColumn: 4, gridRow: 1 }}
          >
            {entry.version || '—'}
          </span>
          {desc ? null : (
            <span
              className="text-tertiary min-w-0 truncate text-sm"
              style={{ gridColumn: 5 }}
            >
              —
            </span>
          )}
          <span
            className="flex items-center justify-center"
            style={{ gridColumn: 6, gridRow: '1 / -1' }}
          >
            <span
              className="inline-flex items-center rounded border px-2 py-0.5 text-xs font-medium"
              style={
                envColors
                  ? {
                      backgroundColor: envColors.bg,
                      borderColor: envColors.border,
                      color: envColors.fg,
                    }
                  : undefined
              }
            >
              {envDisplay}
            </span>
          </span>
          <OpsLogPerformer
            agent={agentMap.get(performer)}
            displayName={displayName}
            performer={performer}
          />
          <TooltipProvider delayDuration={250}>
            <Tooltip>
              <TooltipTrigger asChild>
                <span
                  className="text-tertiary self-center text-right text-xs whitespace-nowrap tabular-nums"
                  style={{ gridColumn: 8, gridRow: '1 / -1' }}
                >
                  {relTime(entry.occurred_at)}
                </span>
              </TooltipTrigger>
              <TooltipContent>{absTime(entry.occurred_at)}</TooltipContent>
            </Tooltip>
          </TooltipProvider>
          <span
            className="text-tertiary flex items-center justify-center self-center"
            style={{ gridColumn: 9, gridRow: '1 / -1' }}
          >
            <ChevronDown
              className={cn(
                'size-3.5 transition-transform',
                isOpen && 'rotate-180 text-primary',
              )}
            />
          </span>
          {desc ? (
            <span
              className="text-secondary min-w-0 truncate text-sm"
              style={{ gridColumn: '3 / 6', gridRow: 2 }}
            >
              {desc}
            </span>
          ) : null}
        </CollapsibleTrigger>
        {isOpen ? (
          <div
            className="border-tertiary border-t border-dashed"
            id={`ops-log-details-${id}`}
          >
            <OperationsLogEntryDetails entry={entry} />
          </div>
        ) : null}
      </div>
    </Collapsible>
  )
})
