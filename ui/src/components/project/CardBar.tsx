import type { ReactNode } from 'react'

import { Link } from 'react-router-dom'

/**
 * The header row of a project Overview card: the title, then an
 * optional link or controls at the right, over a divider.
 */
export function CardBar({
  children,
  className = 'py-4',
  title,
}: {
  children?: ReactNode
  className?: string
  title: ReactNode
}) {
  return (
    <div
      className={`border-tertiary flex flex-wrap items-center justify-between gap-3 border-b px-6 ${className}`}
    >
      <h3 className="text-card-title text-primary m-0 flex items-center gap-2.5">
        {title}
      </h3>
      {children}
    </div>
  )
}

/** The text link at the right of a {@link CardBar}. */
export function CardBarLink({
  children,
  to,
}: {
  children: ReactNode
  to: string
}) {
  return (
    <Link className="text-secondary hover:text-primary text-sm" to={to}>
      {children}
    </Link>
  )
}
