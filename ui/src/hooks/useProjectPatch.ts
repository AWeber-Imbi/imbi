import { useCallback, useEffect, useRef, useState } from 'react'

import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { patchProject } from '@/api/endpoints'
import { extractApiErrorDetail } from '@/lib/apiError'
import { applyJsonPatch, buildDiffPatch } from '@/lib/json-patch'
import { plural } from '@/lib/plural'
import type {
  LifecycleInvocation,
  PatchOperation,
  Project,
  ProjectMutationResponse,
} from '@/types'

const SCORE_REFRESH_INITIAL_DELAY = 3_000
const SCORE_REFRESH_MAX_ATTEMPTS = 5
const SCORE_REFRESH_BACKOFF_FACTOR = 2

export interface UseProjectPatchResult {
  patch: (
    path: string,
    value: unknown,
    options?: { transferRepository?: boolean },
  ) => Promise<void>
  /** The paths that have a PATCH in flight. */
  pendingPaths: ReadonlySet<string>
  scheduleScoreRefresh: () => void
}

export function useProjectPatch(
  orgSlug: string,
  projectId: string,
): UseProjectPatchResult {
  const qc = useQueryClient()
  const [pendingPaths, setPendingPaths] = useState<ReadonlySet<string>>(
    () => new Set(),
  )
  // PATCHes in flight per path; a path stays pending until its last one
  // settles.
  const inFlight = useRef(new Map<string, number>())
  // Per path with a PATCH in flight: the project as it was before the
  // first of those PATCHes, or after the last one the server accepted.
  // A failed PATCH undoes its field to this value, not to its own
  // snapshot, which can hold the value of an earlier failed PATCH.
  const accepted = useRef(new Map<string, Project>())
  // The order of each PATCH, and per path the latest accepted one. When
  // the last PATCH on a path settles, its op is written to the cache.
  const patchSeq = useRef(0)
  // ``read`` is set when a read of the project succeeded after that op
  // was accepted: the read is canonical, so the op is not written.
  const acceptedOp = useRef(
    new Map<string, { op: PatchOperation; read?: boolean; seq: number }>(),
  )
  const scoreRefreshTimer = useRef<null | ReturnType<typeof setTimeout>>(null)
  const scoreRefreshAttempt = useRef(0)

  useEffect(() => {
    return () => {
      if (scoreRefreshTimer.current !== null) {
        clearTimeout(scoreRefreshTimer.current)
      }
    }
  }, [])

  const invalidateScoreQueries = useCallback(() => {
    qc.invalidateQueries({ queryKey: ['project', orgSlug, projectId] })
    qc.invalidateQueries({ queryKey: ['scoreTrend', orgSlug, projectId] })
    qc.invalidateQueries({ queryKey: ['scoreTrend90', orgSlug, projectId] })
    qc.invalidateQueries({
      queryKey: ['projectBreakdown', orgSlug, projectId],
    })
    qc.invalidateQueries({ queryKey: ['scoreHistory', orgSlug, projectId] })
    qc.invalidateQueries({
      queryKey: ['scoreHistoryRaw', orgSlug, projectId],
    })
  }, [qc, orgSlug, projectId])

  const scheduleScoreRefresh = useCallback(() => {
    if (scoreRefreshTimer.current !== null) {
      clearTimeout(scoreRefreshTimer.current)
    }
    scoreRefreshAttempt.current = 0

    const attempt = () => {
      scoreRefreshTimer.current = null
      invalidateScoreQueries()
      scoreRefreshAttempt.current += 1
      if (scoreRefreshAttempt.current < SCORE_REFRESH_MAX_ATTEMPTS) {
        const delay =
          SCORE_REFRESH_INITIAL_DELAY *
          SCORE_REFRESH_BACKOFF_FACTOR ** scoreRefreshAttempt.current
        scoreRefreshTimer.current = setTimeout(attempt, delay)
      }
    }

    scoreRefreshTimer.current = setTimeout(attempt, SCORE_REFRESH_INITIAL_DELAY)
  }, [invalidateScoreQueries])

  const patch = useCallback(
    async (
      path: string,
      value: unknown,
      options?: { transferRepository?: boolean },
    ) => {
      const key = ['project', orgSlug, projectId] as const
      const op = buildOp(path, value)
      const snapshot = qc.getQueryData<Project>(key)
      let optimistic: Project | undefined
      const seq = ++patchSeq.current

      if (snapshot && !inFlight.current.has(path))
        accepted.current.set(path, snapshot)
      inFlight.current.set(path, (inFlight.current.get(path) ?? 0) + 1)
      setPendingPaths((paths) => new Set(paths).add(path))

      try {
        // Apply optimistic update (best-effort; skip if the patch shape
        // cannot be applied locally so the network PATCH still runs).
        if (snapshot) {
          try {
            optimistic = applyJsonPatch(
              snapshot as unknown as Record<string, unknown>,
              [op],
            ) as unknown as Project
            qc.setQueryData<Project>(key, optimistic)
          } catch {
            // Unsupported local patch shape — let the server be the source of truth.
          }
        }

        // Only forward ``options`` when present so a plain patch calls
        // ``patchProject`` with its original 3-arg signature.
        const response: ProjectMutationResponse = options
          ? await patchProject(orgSlug, projectId, [op], options)
          : await patchProject(orgSlug, projectId, [op])
        // Lifecycle plugins (e.g. GitHub repo rename / description sync)
        // run after the project write commits.  Surface failed ones so
        // they're not silent; ``ok``/``skipped`` results are noise from
        // the operator's perspective.
        reportLifecycleFailures(response.lifecycle_results)
        // An earlier PATCH that returns after a later accepted one must
        // not replace the accepted value.
        if (optimistic && seq > (acceptedOp.current.get(path)?.seq ?? 0)) {
          accepted.current.set(path, optimistic)
          acceptedOp.current.set(path, { op, seq })
        }
        // The server PATCH response may echo fields in a different shape than
        // GET returns (e.g. environments as a map vs. an array). Invalidate
        // so the next read comes from the canonical GET.
        qc.invalidateQueries({ queryKey: key })
        // A patch can change delivery mode, types, or environments, and
        // with them the drift verdict. Cancel first: an in-flight first
        // read can predate the patch, and invalidation alone reuses it.
        const verdicts = ['releaseDrift', orgSlug, projectId, 'verdicts']
        await qc.cancelQueries({ queryKey: verdicts })
        qc.invalidateQueries({ queryKey: verdicts })
        // The Projects list carries the same verdict.
        qc.invalidateQueries({ queryKey: ['projects', orgSlug] })
        // Activity events are written synchronously — refresh immediately.
        qc.invalidateQueries({
          queryKey: ['events', orgSlug, projectId],
        })
        scheduleScoreRefresh()
      } catch (error) {
        // Cancel first: a read in flight can predate this failure.
        await qc.cancelQueries({ queryKey: key })
        // Undo only this field, and only while it still holds the
        // optimistic value. A restore of the whole snapshot would erase
        // the values of other patches.
        const current = qc.getQueryData<Project>(key)
        const base = accepted.current.get(path)
        if (base && optimistic && current) {
          // Only the top-level member of this path: the base can be older
          // than other patches that settled since.
          const member = `/${path.split('/')[1]}`
          const revert = buildDiffPatch(
            optimistic as unknown as Record<string, unknown>,
            base as unknown as Record<string, unknown>,
          ).filter((r) => r.path === member)
          const changed = buildDiffPatch(
            optimistic as unknown as Record<string, unknown>,
            current as unknown as Record<string, unknown>,
          )
          if (!changed.some((c) => revert.some((r) => r.path === c.path)))
            qc.setQueryData<Project>(
              key,
              applyJsonPatch(
                current as unknown as Record<string, unknown>,
                revert,
              ) as unknown as Project,
            )
        }
        toast.error(`Save failed: ${extractApiErrorDetail(error)}`)
        // Then read the project again, before the caller resets an editor
        // from it. A failed read keeps the undone field.
        const won = acceptedOp.current.get(path)
        try {
          await qc.invalidateQueries({ queryKey: key }, { throwOnError: true })
          if (won && acceptedOp.current.get(path) === won) won.read = true
        } catch {
          // Keep the undone field and the accepted op.
        }
        throw error
      } finally {
        const left = (inFlight.current.get(path) ?? 1) - 1
        if (left > 0) inFlight.current.set(path, left)
        else {
          // The last PATCH on this path settled. A failed PATCH can have
          // undone the field after another was accepted, so write the
          // accepted value. If none was accepted, keep the rollback.
          const won = acceptedOp.current.get(path)
          const current = qc.getQueryData<Project>(key)
          if (won && !won.read && current) {
            try {
              qc.setQueryData<Project>(
                key,
                applyJsonPatch(current as unknown as Record<string, unknown>, [
                  won.op,
                ]) as unknown as Project,
              )
            } catch {
              // The path no longer applies; the server read corrects it.
            }
          }
          inFlight.current.delete(path)
          accepted.current.delete(path)
          acceptedOp.current.delete(path)
          setPendingPaths((paths) => {
            const next = new Set(paths)
            next.delete(path)
            return next
          })
        }
      }
    },
    [qc, orgSlug, projectId, scheduleScoreRefresh],
  )

  return { patch, pendingPaths, scheduleScoreRefresh }
}

function buildOp(path: string, value: unknown): PatchOperation {
  if (value === null || value === undefined || value === '') {
    return { op: 'remove', path }
  }
  // `add` upserts on object members: creates the key if missing, replaces
  // it if present. Required so first-time sets for blueprint-defined
  // attributes succeed against an RFC 6902 strict server.
  return { op: 'add', path, value }
}

// Toast the slugs of any lifecycle plugins that reported a ``failed``
// invocation -- the Imbi state change succeeded, but a third-party
// sync (e.g. the GitHub plugin renaming the repo) didn't, and the
// operator needs to know.
function reportLifecycleFailures(
  results: LifecycleInvocation[] | undefined,
): void {
  if (!results || results.length === 0) {
    return
  }
  const failed = results.filter((r) => r.status === 'failed')
  if (failed.length === 0) {
    return
  }
  toast.error(
    `${plural(failed.length, { one: '# integration', other: '# integrations' })} failed`,
    {
      description: failed
        .map((r) => `${r.plugin_slug}: ${r.message ?? 'unknown error'}`)
        .join('\n'),
      duration: 10_000,
    },
  )
}
