import logoDark from '@/assets/logo-dark.svg'
import logoLight from '@/assets/logo-light.svg'
import { useTheme } from '@/contexts/ThemeContext'
import { cn } from '@/lib/utils'

/** The logo of the Home link, with a badge for what waits on you. */
export function HomeLogo({
  className,
  waiting,
}: {
  className?: string
  waiting?: number
}) {
  return (
    <span className="relative">
      <Logo className={className} />
      {waiting ? (
        <span className="border-amber-border bg-amber-bg text-amber-text absolute -top-1 -right-1.5 min-w-4 rounded-full border px-1 text-center font-mono text-[10px] leading-4 tabular-nums">
          {waiting}
        </span>
      ) : null}
    </span>
  )
}

/** The Imbi logo for the current theme. */
export function Logo({ className }: { className?: string }) {
  const { isDarkMode } = useTheme()
  return (
    <img
      alt=""
      className={cn('size-6', className)}
      src={isDarkMode ? logoDark : logoLight}
    />
  )
}
