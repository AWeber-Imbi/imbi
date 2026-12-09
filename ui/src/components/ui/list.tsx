import type { ReactNode } from 'react'

import { cn } from '@/lib/utils'

import { Item, ItemGroup } from './item'

/** A dense list of one-line rows (the shadcn Item group). */
export function List({
  children,
  className,
}: {
  children: ReactNode
  className?: string
}) {
  return (
    <ItemGroup className={cn('gap-1 text-[13px]', className)} role="list">
      {children}
    </ItemGroup>
  )
}

/** One truncated row of a List. */
export function ListRow({
  children,
  className,
}: {
  children: ReactNode
  className?: string
}) {
  return (
    <Item
      className={cn('block truncate rounded-none border-0 p-0', className)}
      role="listitem"
    >
      {children}
    </Item>
  )
}
