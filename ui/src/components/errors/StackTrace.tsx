import { Check, ChevronRight, Copy, ExternalLink } from 'lucide-react'

import type { ErrorEvent, ErrorFrame } from '@/api/errors'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { useClipboard } from '@/hooks/useClipboard'
import { useUrlParam } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { plural } from '@/lib/plural'
import { cn } from '@/lib/utils'

import { frameText } from './errorTicket'

export function StackTrace({
  commit,
  event,
  repository,
}: {
  commit?: null | string
  event: ErrorEvent
  repository?: null | string
}) {
  const [frames, setFrames] = useUrlParam<string>('frames', 'app', [
    'app',
    'all',
  ])
  const [params, patch] = useUrlPatch()
  const { copied, copy } = useClipboard()
  const all = event.exceptions.flatMap((e) => e.frames)
  const appCount = all.filter((f) => f.in_app).length
  // With no app frame, "App frames" would show an empty trace.
  const showAll = frames === 'all' || appCount === 0
  // No `open` param opens the first app frame; `none` opens nothing.
  const first = event.exceptions
    .flatMap((e, i) => e.frames.map((f, j) => ({ f, key: `${i}.${j}` })))
    .find((x) => x.f.in_app)?.key
  const linked = params.getAll('open')
  const open = new Set(linked.length ? linked : first ? [first] : [])
  const toggle = (key: string) => {
    const next = new Set(open)
    next.delete('none')
    if (!next.delete(key)) next.add(key)
    patch({ open: next.size ? [...next] : 'none' })
  }

  if (all.length === 0)
    return (
      <p className="text-secondary text-sm">This event has no stack trace.</p>
    )

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        <span className="text-secondary text-sm">
          {plural(appCount, { one: '# app frame', other: '# app frames' })} of{' '}
          {all.length}
        </span>
        <SegmentedControl
          aria-label="Frames"
          onValueChange={setFrames}
          value={frames}
        >
          <SegmentedControlItem value="app">App frames</SegmentedControlItem>
          <SegmentedControlItem value="all">All frames</SegmentedControlItem>
        </SegmentedControl>
        <Button
          className="ml-auto"
          onClick={() => void copy(stackText(event))}
          size="sm"
          variant="ghost"
        >
          {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
          {copied ? 'Copied' : 'Copy as text'}
        </Button>
      </div>
      {event.exceptions.map((exception, i) => (
        <div key={i}>
          {i > 0 && (
            <div className="text-secondary mb-1 text-xs">
              Raised while handling
            </div>
          )}
          <div className="text-primary mb-1 font-mono text-sm wrap-break-word">
            {exception.type}: {exception.value}
          </div>
          <ul className="border-tertiary divide-tertiary divide-y rounded-md border">
            {exception.frames.map((frame, j) => {
              if (!showAll && !frame.in_app) return null
              const key = `${i}.${j}`
              const isOpen = open.has(key)
              const url = sourceUrl(frame, repository, commit)
              const variables = Object.entries(frame.variables ?? {})
              return (
                <li key={key}>
                  <button
                    aria-expanded={isOpen}
                    className="hover:bg-tertiary flex w-full items-center gap-2 px-3 py-2 text-left"
                    onClick={() => toggle(key)}
                    type="button"
                  >
                    <ChevronRight
                      aria-hidden
                      className={cn('size-3.5 shrink-0', isOpen && 'rotate-90')}
                    />
                    <span className="min-w-0 flex-1 truncate font-mono text-xs">
                      {frameText(frame)}
                    </span>
                    <Badge variant={frame.in_app ? 'warning' : 'neutral'}>
                      {frame.in_app ? 'App' : 'Library'}
                    </Badge>
                  </button>
                  {isOpen && (
                    <div className="bg-secondary space-y-2 px-4 py-3 font-mono text-xs">
                      {frame.source_lines?.length ? (
                        <pre className="overflow-x-auto">
                          {frame.source_lines.map(([n, text]) => (
                            <div
                              className={cn(
                                n === frame.line && 'bg-warning font-medium',
                              )}
                              key={n}
                            >
                              <span className="text-tertiary mr-3">{n}</span>
                              {text}
                            </div>
                          ))}
                        </pre>
                      ) : (
                        <div className="text-secondary font-sans">
                          There are no source lines for this frame.
                        </div>
                      )}
                      {variables.length > 0 && (
                        <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1">
                          {variables.map(([name, value]) => (
                            <div className="contents" key={name}>
                              <dt className="text-secondary">{name}</dt>
                              <dd className="wrap-break-word">{value}</dd>
                            </div>
                          ))}
                        </dl>
                      )}
                      {url && (
                        <a
                          className="text-info inline-flex items-center gap-1 font-sans hover:underline"
                          href={url}
                          rel="noreferrer"
                          target="_blank"
                        >
                          Open line {frame.line} at this commit
                          <ExternalLink className="size-3" />
                        </a>
                      )}
                    </div>
                  )}
                </li>
              )
            })}
          </ul>
        </div>
      ))}
    </div>
  )
}

/** A link to a line of a file at the commit of the error. */
function sourceUrl(
  frame: ErrorFrame,
  repository?: null | string,
  commit?: null | string,
): null | string {
  if (!repository || !commit || !frame.file || !frame.line) return null
  // Only a path in the repository, not a URL or a path of the host.
  if (/^(\/|[a-z]+:)/i.test(frame.file)) return null
  return `${repository.replace(/\/$/, '')}/blob/${commit}/${frame.file}#L${frame.line}`
}

function stackText(event: ErrorEvent): string {
  return event.exceptions
    .map((e) =>
      [
        `${e.type}: ${e.value}`,
        ...e.frames.map((f) => `  ${frameText(f)}`),
      ].join('\n'),
    )
    .join('\nRaised while handling\n')
}
