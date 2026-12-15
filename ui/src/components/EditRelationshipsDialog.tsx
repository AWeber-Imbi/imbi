import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Search } from 'lucide-react'

import {
  addProjectRelationship,
  getProjects,
  removeProjectRelationship,
} from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Sk } from '@/components/ui/skeleton'
import { useOrganization } from '@/contexts/OrganizationContext'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import type { Project, ProjectRelationship } from '@/types'

// A project offered in the list: either from the project list, or a
// dependency taken from the relationships (which carry no project_types).
type Candidate = Pick<
  ProjectRelationship['project'],
  'id' | 'name' | 'slug'
> & {
  project_types?: Project['project_types']
}

interface EditRelationshipsDialogProps {
  isOpen: boolean
  onClose: () => void
  projectId: string
  projectName: string
  relationships: ProjectRelationship[]
}

export function EditRelationshipsDialog({
  isOpen,
  onClose,
  projectId,
  projectName,
  relationships,
}: EditRelationshipsDialogProps) {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug || ''
  const queryClient = useQueryClient()
  const searchRef = useRef<HTMLInputElement>(null)

  const [search, setSearch] = useState('')
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [hasInitialized, setHasInitialized] = useState(false)

  // Existing outbound dependency IDs
  const existingIds = useMemo(
    () =>
      new Set(
        relationships
          .filter((r) => r.direction === 'outbound')
          .map((r) => r.project.id),
      ),
    [relationships],
  )

  // Initialize selection from existing relationships when dialog opens
  useEffect(() => {
    if (isOpen && !hasInitialized) {
      setSelected(new Set(existingIds))
      setSearch('')
      mutation.reset()
      setHasInitialized(true)
    }
    if (!isOpen) {
      setHasInitialized(false)
    }
    // mutation.reset is called at most once per open; excluding `mutation` avoids
    // re-running this effect on every render (useMutation returns a new object).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isOpen, existingIds, hasInitialized])

  // Focus search on open
  useEffect(() => {
    if (isOpen) {
      const timer = setTimeout(() => searchRef.current?.focus(), 100)
      return () => clearTimeout(timer)
    }
  }, [isOpen])

  const {
    data: allProjects = [],
    isError,
    isLoading,
  } = useQuery({
    enabled: !!orgSlug && isOpen,
    queryFn: ({ signal }) => getProjects(orgSlug, signal),
    queryKey: ['projects', orgSlug],
  })

  // All projects except the current one, sorted alphabetically. The project
  // list hides archived projects, so existing dependencies are merged in from
  // the relationships; that keeps archived ones removable.
  const candidates = useMemo(() => {
    const byId = new Map<string, Candidate>()
    for (const p of allProjects) byId.set(p.id, p)
    for (const r of relationships) {
      if (r.direction === 'outbound' && !byId.has(r.project.id)) {
        byId.set(r.project.id, r.project)
      }
    }
    return [...byId.values()]
      .filter((p) => p.id !== projectId)
      .sort((a, b) => a.name.localeCompare(b.name))
  }, [allProjects, projectId, relationships])

  // Filtered by search
  const filtered = useMemo(() => {
    if (!search.trim()) return candidates
    const q = search.toLowerCase()
    return candidates.filter(
      (p) =>
        p.name.toLowerCase().includes(q) ||
        p.slug.toLowerCase().includes(q) ||
        (p.project_types || []).some((pt) => pt.name.toLowerCase().includes(q)),
    )
  }, [candidates, search])

  const toggle = useCallback((id: string) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }, [])

  // Compute diff
  const added = useMemo(
    () => [...selected].filter((id) => !existingIds.has(id)),
    [selected, existingIds],
  )
  const removed = useMemo(
    () => [...existingIds].filter((id) => !selected.has(id)),
    [selected, existingIds],
  )
  const changeCount = added.length + removed.length

  const mutation = useMutation({
    // The bulk PUT was retired in favor of per-target edges, so apply the
    // diff as individual POST (add) / DELETE (remove) calls in parallel.
    mutationFn: async () => {
      const results = await Promise.allSettled([
        ...added.map((id) => addProjectRelationship(orgSlug, projectId, id)),
        ...removed.map((id) =>
          removeProjectRelationship(orgSlug, projectId, id),
        ),
      ])

      const failures = results.filter(
        (result): result is PromiseRejectedResult =>
          result.status === 'rejected',
      )
      if (failures.length > 0) {
        throw failures[0].reason
      }
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['project-relationships', orgSlug, projectId],
      })
      queryClient.invalidateQueries({
        queryKey: queryKeys.projectsGraph(orgSlug),
      })
      onClose()
    },
  })

  const handleSave = () => {
    if (changeCount === 0) {
      onClose()
      return
    }
    mutation.mutate()
  }

  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open={isOpen}>
      <DialogContent className="sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>Edit Relationships</DialogTitle>
          <DialogDescription>
            Select projects that <strong>{projectName}</strong> depends on.
          </DialogDescription>
        </DialogHeader>

        <div className="p-6">
          {/* Search */}
          <div className="relative">
            <Search className="absolute top-1/2 left-3 size-4 -translate-y-1/2 text-slate-400 dark:text-slate-500" />
            <Input
              className="pl-9"
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Search projects..."
              ref={searchRef}
              type="text"
              value={search}
            />
          </div>

          {/* Project list */}
          <div className="-mx-6 mt-4 h-100 overflow-y-auto border-y px-6 py-1">
            {isLoading ? (
              <RelationshipListSkeleton />
            ) : isError ? (
              <p className="py-8 text-center text-sm text-red-600 dark:text-red-400">
                Failed to load projects. Please try again.
              </p>
            ) : filtered.length === 0 ? (
              <p className="py-8 text-center text-sm text-slate-500 dark:text-slate-400">
                {search
                  ? 'No projects match your search'
                  : 'No projects available'}
              </p>
            ) : (
              filtered.map((p) => {
                const isChecked = selected.has(p.id)
                const wasChecked = existingIds.has(p.id)
                const isChanged = isChecked !== wasChecked
                const typeLabel = (p.project_types || [])
                  .map((pt) => pt.name)
                  .join(', ')

                return (
                  <Label
                    className={`flex cursor-pointer items-center gap-3 rounded-md px-2 py-2 transition-colors hover:bg-slate-50 hover:dark:bg-slate-700 ${
                      isChanged ? 'bg-amber-50 dark:bg-amber-900/30' : ''
                    }`}
                    key={p.id}
                  >
                    <Checkbox
                      checked={isChecked}
                      onCheckedChange={() => toggle(p.id)}
                    />
                    <span className="min-w-0 flex-1 truncate text-sm font-medium text-slate-900 dark:text-slate-100">
                      {p.name}
                    </span>
                    {typeLabel && (
                      <span className="shrink-0 text-xs text-slate-400 dark:text-slate-500">
                        {typeLabel}
                      </span>
                    )}
                  </Label>
                )
              })
            )}
          </div>
        </div>

        {/* Summary + actions */}
        <DialogFooter className="items-center gap-2 sm:justify-between">
          <div className="text-xs text-slate-500 dark:text-slate-400">
            {changeCount > 0 ? (
              <>
                {added.length > 0 && (
                  <span className="text-success">+{added.length} added</span>
                )}
                {added.length > 0 && removed.length > 0 && ', '}
                {removed.length > 0 && (
                  <span className="text-danger">-{removed.length} removed</span>
                )}
              </>
            ) : (
              <span>{selected.size} dependencies</span>
            )}
          </div>
          <div className="flex gap-2">
            <Button onClick={onClose} size="sm" variant="outline">
              Cancel
            </Button>
            <Button
              className="bg-action text-action-foreground hover:bg-action-hover"
              disabled={mutation.isPending}
              onClick={handleSave}
              size="sm"
            >
              {mutation.isPending
                ? 'Saving...'
                : changeCount > 0
                  ? `Save ${plural(changeCount, { one: '# change', other: '# changes' })}`
                  : 'Done'}
            </Button>
          </div>
        </DialogFooter>

        {mutation.isError && (
          <p className="text-danger text-center text-sm">
            Failed to save. Please try again.
          </p>
        )}
      </DialogContent>
    </Dialog>
  )
}

function RelationshipListSkeleton() {
  return (
    <div className="space-y-1">
      {[180, 150, 200, 130, 170, 160, 140].map((w, i) => (
        <div className="flex items-center gap-3 px-2 py-2" key={i}>
          <Sk h={16} r={2} w={16} />
          <Sk h={14} w={w} />
        </div>
      ))}
    </div>
  )
}
