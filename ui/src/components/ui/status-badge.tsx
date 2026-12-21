import type { HTMLAttributes } from 'react'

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
import { STATUS_TEXT } from '@/lib/status-colors'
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

/** A Badge in the color of its status, with the status icon. */
export function StatusBadge({
  children,
  className,
  status,
  ...props
}: Omit<BadgeProps, 'variant'> & { status: StatusKind }) {
  return (
    <Badge
      className={cn('gap-1', className)}
      variant={KINDS[status].variant}
      {...props}
    >
      <StatusIcon status={status} />
      {children}
    </Badge>
  )
}

/**
 * A color-only status marker (`className` sets its shape and color), and the
 * status icon that replaces it in a color vision mode. The `status-dot` rule
 * in index.css hides the marker in those modes.
 */
export function StatusDot({
  className,
  status,
  ...props
}: HTMLAttributes<HTMLSpanElement> & { status: StatusKind }) {
  return (
    <>
      <span className={cn('status-dot', className)} {...props} />
      {/* The icon takes the status color, not the text color of the row. */}
      <StatusIcon className={STATUS_TEXT[status]} status={status} />
    </>
  )
}

/**
 * The icon of a status. The `status-icon` rule in index.css hides it, and
 * shows it only in a color vision mode, so that a status does not show its
 * meaning by color alone.
 */
export function StatusIcon({
  className,
  status,
}: {
  className?: string
  status: StatusKind
}) {
  const Icon = KINDS[status].icon
  return (
    <Icon
      aria-hidden
      className={cn('status-icon size-3 shrink-0', className)}
    />
  )
}
