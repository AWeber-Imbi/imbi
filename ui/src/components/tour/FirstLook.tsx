import {
  type CSSProperties,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from 'react'

import { useLocation } from 'react-router-dom'

import { createPortal } from 'react-dom'

import { useStoredState } from '@/components/agents/useStoredState'
import { useShortcuts } from '@/components/shortcuts/ShortcutsContext'
import { Button } from '@/components/ui/button'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import { useVisibleZones } from '@/components/ZoneNav'
import { useNavAccess } from '@/hooks/useNavAccess'
import { canSee } from '@/lib/nav'

import { gateFor, MOVE_GROUPS } from './firstLookMoves'

type Ending = 'done' | 'skipped'

interface Step {
  /** The `data-tour` value of the element to highlight; none: centered. */
  anchor?: string
  body: ReactNode
  /**
   * The `data-tour` element the card points at, at its bottom end.
   * Default: `anchor`.
   */
  card?: string
  /**
   * The `data-tour` element that must be visible for the step to run.
   * Default: `anchor`. The Customize dialog step checks its button,
   * because the dialog opens only when the step starts.
   */
  check?: string
  id: string
  title: string
}

// The viewport height share where a step with no anchor centers its card.
const CENTER_TOP = 0.3

/**
 * The First Look tour: a dimmed page, one highlighted element per step,
 * and a card anchored to it. It starts by itself once per user and
 * organization, on Home; `replay` > 0 starts it again.
 */
export function FirstLook({
  orgSlug,
  replay,
}: {
  orgSlug: string
  replay: number
}) {
  const [ending, setEnding] = useStoredState<Ending | null>(
    `firstLook.${orgSlug}`,
    null,
    (raw) => (raw === 'done' || raw === 'skipped' ? raw : undefined),
  )
  const { pathname } = useLocation()
  const steps = useSteps()
  const shortcuts = useShortcuts()
  const [run, setRun] = useState<null | { at: number; steps: Step[] }>(null)
  const returnTo = useRef<Element | null>(null)

  const start = useCallback(() => {
    returnTo.current = document.activeElement
    setRun({ at: 0, steps: steps.filter(isVisible) })
  }, [steps])

  const onHome = pathname === '/dashboard' || pathname.startsWith('/dashboard/')
  useEffect(() => {
    if (ending === null && onHome && run === null) start()
    // Only the first visit to Home starts it; `start` changes with the
    // steps, which must not restart a tour.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ending, onHome])

  useEffect(() => {
    if (replay > 0) start()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [replay])

  const step = run?.steps[run.at]
  const inDialog = step?.id === 'customize-dialog'
  const customize = shortcuts?.customize
  useEffect(() => {
    if (run) customize?.(inDialog && 'tour')
  }, [customize, inDialog, run])

  const end = (how: Ending) => {
    setEnding(how)
    setRun(null)
    if (inDialog) customize?.(false)
    const target = returnTo.current
    // After the card unmounts, so its focus scope lets go.
    setTimeout(() => {
      if (target instanceof HTMLElement && target.isConnected) target.focus()
    }, 0)
  }

  if (!run || !step) return null
  const last = run.at === run.steps.length - 1
  return (
    <TourStep
      back={run.at > 0 ? () => setRun({ ...run, at: run.at - 1 }) : undefined}
      count={run.steps.length}
      // A new step mounts a new card, so it is announced, and it waits
      // for its anchor: the card of the Customize dialog step must mount
      // after the dialog to be the top layer for focus and clicks.
      key={step.id}
      next={last ? () => end('done') : () => setRun({ ...run, at: run.at + 1 })}
      nextLabel={run.at === 0 ? 'Take the tour' : last ? 'Done' : 'Next'}
      onEscape={() => end(last ? 'done' : 'skipped')}
      position={run.at + 1}
      skip={last ? undefined : () => end('skipped')}
      step={step}
    />
  )
}

/** The element of a `data-tour` value, if any. */
function anchorOf(id: string): Element | null {
  return document.querySelector(`[data-tour="${id}"]`)
}

/** Whether a step can run: its anchor is in the page and shown. */
function isVisible(step: Step): boolean {
  const id = step.check ?? step.anchor
  if (!id) return true
  return (anchorOf(id)?.getClientRects().length ?? 0) > 0
}

/** The card of one step, over the dimmed page. */
function TourStep({
  back,
  count,
  next,
  nextLabel,
  onEscape,
  position,
  skip,
  step,
}: {
  back?: () => void
  count: number
  next: () => void
  nextLabel: string
  onEscape: () => void
  position: number
  skip?: () => void
  step: Step
}) {
  const rect = useAnchorRect(step.anchor)
  const cardRect = useAnchorRect(step.card)
  const titleId = useId()
  const primary = useRef<HTMLButtonElement>(null)
  // A step with an anchor waits for it (the Customize dialog opens).
  if (step.anchor && !rect) return null
  const box = rect
    ? {
        height: rect.height + 8,
        left: rect.left - 4,
        top: rect.top - 4,
        width: rect.width + 8,
      }
    : {
        height: 0,
        left: window.innerWidth / 2,
        top: window.innerHeight * CENTER_TOP,
        width: 0,
      }
  const at = cardRect
    ? {
        height: cardRect.height,
        left: cardRect.left,
        top: cardRect.top,
        width: cardRect.width,
      }
    : box
  // The dim is four panels around the hole: Chrome does not paint a
  // box-shadow or outline as large as the viewport.
  const panels: CSSProperties[] = [
    { height: box.top, left: 0, right: 0, top: 0 },
    { bottom: 0, left: 0, right: 0, top: box.top + box.height },
    { height: box.height, left: 0, top: box.top, width: box.left },
    { height: box.height, left: box.left + box.width, right: 0, top: box.top },
  ]
  return createPortal(
    <div className="fixed inset-0 z-60" data-first-look>
      {panels.map((style, i) => (
        <div
          aria-hidden
          className="absolute bg-black/50 transition-all duration-200"
          key={i}
          style={style}
        />
      ))}
      {rect && (
        <div
          aria-hidden
          className="border-amber-border absolute rounded-lg border-2 transition-all duration-200"
          style={box}
        />
      )}
      <Popover modal open>
        <PopoverTrigger asChild>
          <div aria-hidden className="pointer-events-none fixed" style={at} />
        </PopoverTrigger>
        <PopoverContent
          align={cardRect ? 'end' : 'center'}
          aria-labelledby={titleId}
          className="z-70 flex w-80 flex-col gap-3"
          collisionPadding={16}
          data-tour-card
          onCloseAutoFocus={(e) => e.preventDefault()}
          onEscapeKeyDown={onEscape}
          onInteractOutside={(e) => e.preventDefault()}
          onOpenAutoFocus={(e) => {
            e.preventDefault()
            primary.current?.focus()
          }}
          side="bottom"
          sideOffset={12}
        >
          <p className="text-tertiary text-xs tabular-nums">
            {position} of {count}
          </p>
          <h2 className="text-base font-semibold" id={titleId}>
            {step.title}
          </h2>
          <div className="text-secondary flex flex-col gap-2 text-sm">
            {step.body}
          </div>
          <div className="mt-1 flex items-center gap-2">
            {skip && (
              <Button onClick={skip} size="sm" variant="ghost">
                Skip
              </Button>
            )}
            <div className="ml-auto flex gap-2">
              {back && (
                <Button onClick={back} size="sm" variant="outline">
                  Back
                </Button>
              )}
              <Button onClick={next} ref={primary} size="sm">
                {nextLabel}
              </Button>
            </div>
          </div>
        </PopoverContent>
      </Popover>
    </div>,
    document.body,
  )
}

/**
 * The viewport box of the `data-tour` element `id`, kept current on
 * every frame, so the highlight follows scroll, resize and animation.
 */
function useAnchorRect(id: string | undefined): DOMRect | null {
  const [rect, setRect] = useState<DOMRect | null>(null)
  useEffect(() => {
    if (!id) {
      setRect(null)
      return
    }
    let frame = 0
    let last = ''
    const tick = () => {
      const r = anchorOf(id)?.getBoundingClientRect() ?? null
      const key = r ? `${r.top},${r.left},${r.width},${r.height}` : ''
      if (key !== last) {
        last = key
        setRect(r && r.width + r.height > 0 ? r : null)
      }
      frame = requestAnimationFrame(tick)
    }
    tick()
    return () => cancelAnimationFrame(frame)
  }, [id])
  return rect
}

/** Every step, with those the user cannot see by gate left out. */
function useSteps(): Step[] {
  const zones = useVisibleZones()
  const access = useNavAccess()
  return useMemo(() => {
    const moved = MOVE_GROUPS.map((g) => ({
      ...g,
      moves: g.moves.filter((m) => canSee(gateFor(m.path), access)),
    })).filter((g) => g.moves.length > 0)
    return [
      {
        body: <p>Imbi has a new layout. Here&apos;s what moved.</p>,
        id: 'welcome',
        title: 'A first look at the new Imbi',
      },
      {
        anchor: 'zones',
        body: (
          <ul className="flex flex-col gap-1">
            {zones
              .filter(({ zone }) => zone.id !== 'home')
              .map(({ pages, zone }) => (
                <li key={zone.id}>
                  <span className="text-primary font-medium">
                    {zone.label}:
                  </span>{' '}
                  {pages.map((p) => p.label).join(', ')}
                </li>
              ))}
          </ul>
        ),
        id: 'zones',
        title: 'Zones',
      },
      ...moved.map(
        (g): Step => ({
          anchor: g.anchor,
          body: (
            <ul className="flex flex-col gap-1">
              {g.moves.map((m) => (
                <li key={m.path}>
                  {m.from} <span aria-hidden>→</span>
                  <span className="sr-only">moved to</span>{' '}
                  <span className="text-primary font-medium">{m.to}</span>
                </li>
              ))}
            </ul>
          ),
          id: g.id,
          title: g.title,
        }),
      ),
      {
        anchor: 'home',
        body: (
          <>
            <p>The logo opens Home. Its badge counts what waits on you.</p>
            <p>Tickets › Waiting on me is the To do tab of Home now.</p>
          </>
        ),
        id: 'home',
        title: 'Home is the logo',
      },
      {
        anchor: 'customize',
        body: (
          <p>
            The sliders button customizes your shortcut bar: the pages and
            projects you open most, one click away.
          </p>
        ),
        id: 'customize',
        title: 'Your shortcut bar',
      },
      {
        anchor: 'customize-dialog',
        body: (
          <ul className="flex list-disc flex-col gap-1 pl-4">
            <li>Search pages and projects to pin them.</li>
            <li>Right-click a shortcut to rename, move or unpin it.</li>
            <li>Change the display mode here.</li>
          </ul>
        ),
        // The dialog fills most of the screen: point at its controls.
        card: 'customize-controls',
        check: 'customize',
        id: 'customize-dialog',
        title: 'Customize the bar',
      },
      {
        body: <p>Replay the tour any time from your user menu.</p>,
        id: 'done',
        title: 'That’s it',
      },
    ]
  }, [access, zones])
}
