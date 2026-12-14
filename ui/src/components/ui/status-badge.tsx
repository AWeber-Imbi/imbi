import {
  CircleCheck,
  CircleX,
  Clock,
  Info,
  LoaderCircle,
  type LucideIcon,
  TriangleAlert,
} from 'lucide-react'

import { Badge, type BadgeProps } from '@/components/ui/badge'
import { cn } from '@/lib/utils'

/** The kind of a status. It sets the badge color and the icon. */
export type StatusKind =
  | 'danger'
  | 'info'
  | 'neutral'
  | 'pending'
  | 'running'
  | 'success'
  | 'warning'

// A neutral status has no color meaning, so it has no icon.
const KINDS: Record<
  StatusKind,
  { icon: LucideIcon | null; variant: BadgeProps['variant'] }
> = {
  danger: { icon: CircleX, variant: 'danger' },
  info: { icon: Info, variant: 'info' },
  neutral: { icon: null, variant: 'neutral' },
  pending: { icon: Clock, variant: 'neutral' },
  running: { icon: LoaderCircle, variant: 'info' },
  success: { icon: CircleCheck, variant: 'success' },
  warning: { icon: TriangleAlert, variant: 'warning' },
}

/**
 * A Badge in the color of its status, with the status icon. The
 * `status-icon` rule in index.css hides the icon, and shows it only in a
 * color vision mode, so that a status does not show its meaning by color
 * alone.
 */
export function StatusBadge({
  children,
  className,
  status,
  ...props
}: Omit<BadgeProps, 'variant'> & { status: StatusKind }) {
  const { icon: Icon, variant } = KINDS[status]
  return (
    <Badge className={cn('gap-1', className)} variant={variant} {...props}>
      {Icon && <Icon aria-hidden className="status-icon size-3 shrink-0" />}
      {children}
    </Badge>
  )
}
