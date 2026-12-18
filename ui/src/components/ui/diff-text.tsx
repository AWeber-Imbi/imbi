import { cn } from '@/lib/utils'

/** Unified diff text with added, removed and hunk lines colored. */
export function DiffText({
  className,
  text,
}: {
  className?: string
  text: string
}) {
  return (
    <pre
      className={cn(
        'bg-secondary overflow-auto p-3 font-mono text-xs leading-5',
        className,
      )}
    >
      {text.split('\n').map((line, i) => (
        <div
          className={cn(
            line.startsWith('+') && !line.startsWith('+++') && 'text-success',
            line.startsWith('-') && !line.startsWith('---') && 'text-danger',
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
