/* eslint-disable react-refresh/only-export-components */
import * as React from 'react'

import { cva, type VariantProps } from 'class-variance-authority'

import { cn } from '@/lib/utils'

/** The text color of each status badge variant. */
const badgeText = {
  danger: 'text-danger',
  info: 'text-info',
  neutral: 'text-secondary',
  success: 'text-success',
  warning: 'text-warning',
} as const

const badgeVariants = cva(
  'inline-flex items-center rounded px-2 py-0.5 text-xs font-medium transition-colors focus:ring-2 focus:ring-ring focus:ring-offset-2 focus:outline-none',
  {
    defaultVariants: {
      variant: 'default',
    },
    variants: {
      variant: {
        accent: 'border border-transparent bg-accent text-accent',
        danger: `border border-transparent bg-danger ${badgeText.danger}`,
        default:
          'border border-transparent bg-action text-action-foreground hover:bg-action-hover',
        destructive:
          'border border-transparent bg-destructive text-destructive-foreground hover:bg-destructive/80',
        info: `border border-transparent bg-info ${badgeText.info}`,
        neutral: `border border-transparent bg-tertiary ${badgeText.neutral}`,
        outline: 'border border-secondary text-primary',
        secondary:
          'border border-transparent bg-secondary text-primary hover:bg-secondary/80',
        success: `border border-transparent bg-success ${badgeText.success}`,
        warning: `border border-transparent bg-warning ${badgeText.warning}`,
      },
    },
  },
)

export interface BadgeProps
  extends
    React.HTMLAttributes<HTMLDivElement>,
    VariantProps<typeof badgeVariants> {}

function Badge({ className, variant, ...props }: BadgeProps) {
  return (
    <div className={cn(badgeVariants({ variant }), className)} {...props} />
  )
}

export { Badge, badgeText, badgeVariants }
