import type { ProjectSchemaSectionProperty } from '@/api/endpoints'
import { Badge } from '@/components/ui/badge'
import { getIcon, useIconRegistryVersion } from '@/lib/icons'
import {
  applyDisplayFormat,
  COLOR_BADGE,
  formatFieldValue,
} from '@/lib/project-field-formatting'
import { resolveColor, resolveIcon } from '@/lib/ui-maps'
import { cn } from '@/lib/utils'
import type { TicketSummaryField } from '@/types'

/**
 * The summary fields of a ticket as small chips: "<title>: <value>",
 * colored and iconed by the field's `x-ui` maps like the field is
 * elsewhere, else neutral. Renders nothing when there are none.
 */
export function SummaryChips({
  className,
  fields,
}: {
  className?: string
  fields?: TicketSummaryField[]
}) {
  // Re-render when an icon set finishes loading.
  useIconRegistryVersion()
  if (!fields?.length) return null
  return (
    <span className={cn('inline-flex flex-wrap gap-1', className)}>
      {fields.map((field) => {
        // The response sends x-ui as a plain object: read its maps with
        // the schema's types, as the attribute rows do.
        const xUi = (field['x-ui'] ?? {}) as NonNullable<
          ProjectSchemaSectionProperty['x-ui']
        >
        const maps = {
          colorAge: xUi['color-age'],
          colorMap: xUi['color-map'],
          colorRange: xUi['color-range'],
          iconAge: xUi['icon-age'],
          iconMap: xUi['icon-map'],
          iconRange: xUi['icon-range'],
        }
        const color = resolveColor(maps, field.value)
        const iconName = resolveIcon(maps, field.value)
        const Icon = iconName ? getIcon(iconName) : null
        const value = applyDisplayFormat(
          formatFieldValue(field.value, field) ?? '',
          field['x-display'],
        )
        return (
          <Badge
            className="max-w-48 min-w-0 gap-1 py-0 font-normal"
            key={field.key}
            title={`${field.title}: ${value}`}
            variant={(color && COLOR_BADGE[color]) || 'neutral'}
          >
            {Icon && <Icon aria-hidden className="size-3 shrink-0" />}
            <span className="min-w-0 truncate">
              <span className="opacity-70">{field.title}:</span>{' '}
              <span className="font-medium">{value}</span>
            </span>
          </Badge>
        )
      })}
    </span>
  )
}
