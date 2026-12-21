import {
  CircleCheck,
  CircleMinus,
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

const KINDS: Record<
  StatusKind,
  { icon: LucideIcon; variant: BadgeProps['variant'] }
> = {
  danger: { icon: CircleX, variant: 'danger' },
  info: { icon: Info, variant: 'info' },
  neutral: { icon: CircleMinus, variant: 'neutral' },
  pending: { icon: Clock, variant: 'neutral' },
  running: { icon: LoaderCircle, variant: 'info' },
  success: { icon: CircleCheck, variant: 'success' },
  warning: { icon: TriangleAlert, variant: 'warning' },
}

/**
 * A Badge in the color of its status, with the status icon. `variant`
 * keeps a badge color that differs from the color of the status.
 */
export function StatusBadge({
  children,
  className,
  status,
  variant,
  ...props
}: BadgeProps & { status: StatusKind }) {
  return (
    <Badge
      className={cn('gap-1', className)}
      variant={variant ?? KINDS[status].variant}
      {...props}
    >
      <StatusIcon status={status} />
      {children}
    </Badge>
  )
}

/**
 * The icon of a status. The `status-icon` rule in index.css hides it, and
 * shows it only in a color vision mode, so that a status does not show its
 * meaning by color alone.
 */
export function StatusIcon({ status }: { status: StatusKind }) {
  const Icon = KINDS[status].icon
  return <Icon aria-hidden className="status-icon size-3 shrink-0" />
}
