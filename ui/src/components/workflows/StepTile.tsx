import type { ReactNode } from 'react'

import { EntityIcon } from '@/components/ui/entity-icon'
import { cn } from '@/lib/utils'

import { stepIcon, tileClass } from './stepStyle'
import type { StepType } from './types'

/** The icon of a step type, on the tile of its category. */
export function StepTile({
  className,
  step,
  type,
}: {
  className?: string
  /** The type of the step, also when the server does not know it. */
  step: string
  type: StepType | undefined
}) {
  const Icon = stepIcon(step)
  return (
    <span
      aria-hidden
      className={cn(
        'flex size-7 shrink-0 items-center justify-center rounded-md',
        tileClass(step, type?.category ?? 'logic'),
        className,
      )}
    >
      {type?.icon ? (
        <EntityIcon className="size-4" icon={type.icon} />
      ) : (
        <Icon className="size-4" />
      )}
    </span>
  )
}

/** The name of a step or a value, as a chip. */
export function Token({ children }: { children: ReactNode }) {
  return (
    <span className="bg-info text-chip text-info inline-flex max-w-full items-center rounded-md px-1.5 leading-5">
      <span className="truncate">{children}</span>
    </span>
  )
}
