import { cn } from '@/lib/utils'

/** Unified diff text with added, removed and hunk lines colored. */
export function DiffText({
  className,
  text,
}: {
  className?: string
  text: string
}) {
  // The `---`/`+++` file header lines come before the first hunk. In a
  // hunk, `----` is a removed `---` line (a markdown fence or rule).
  let header = true
  const lines = text.split('\n').map((line) => {
    if (line.startsWith('@@')) header = false
    return { header, line }
  })
  return (
    <pre
      className={cn(
        'bg-secondary overflow-auto p-3 font-mono text-xs leading-5',
        className,
      )}
    >
      {lines.map(({ header, line }, i) => (
        <div
          className={cn(
            !header && line.startsWith('+') && 'text-success',
            !header && line.startsWith('-') && 'text-danger',
            line.startsWith('@@') && 'text-tertiary',
          )}
          key={i}
        >
          {line || ' '}
        </div>
      ))}
    </pre>
  )
}
