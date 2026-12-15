import { useMemo, useState } from 'react'

import { useNavigate } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  archiveProject,
  deleteProject,
  getTagFormats,
  listLinkDefinitions,
  listProjectPlugins,
  unarchiveProject,
} from '@/api/endpoints'
import { VersionFormatsEditor } from '@/components/admin/project-types/VersionFormatsEditor'
import { EditLinksCard } from '@/components/EditLinksCard'
import { IntegrationsCard } from '@/components/IntegrationsCard'
import { ProjectPluginsSection } from '@/components/project/ProjectPluginsSection'
import { Button } from '@/components/ui/button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useProjectLifecycleSync } from '@/hooks/useLifecycleSync'
import { useProjectPatch } from '@/hooks/useProjectPatch'
import { extractApiErrorDetail } from '@/lib/apiError'
import {
  DEFAULT_DELIVERY_MODE,
  DELIVERY_MODE_OPTIONS,
  type DeliveryMode,
} from '@/lib/delivery'
import { plural } from '@/lib/plural'
import type { Project } from '@/types'

// fallow-ignore-next-line complexity
export function ProjectSettingsTab({ project }: { project: Project }) {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug || ''
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const { patch, pendingPaths } = useProjectPatch(orgSlug, project.id)
  const [deleteConfirmSlug, setDeleteConfirmSlug] = useState('')
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false)
  const [deleteRepository, setDeleteRepository] = useState(true)
  const [showArchiveConfirm, setShowArchiveConfirm] = useState(false)
  const isArchived = project.archived === true
  // Unknown values (a project written by a newer API) fall back to the
  // default rather than rendering an empty select.
  const deliveryMode: DeliveryMode =
    DELIVERY_MODE_OPTIONS.find((o) => o.value === project.delivery_mode)
      ?.value ?? DEFAULT_DELIVERY_MODE
  const deliveryOption = DELIVERY_MODE_OPTIONS.find(
    (o) => o.value === deliveryMode,
  )

  // Remounts the version formats editor so a rejected save shows the
  // restored project value again.
  const [formatsEditorKey, setFormatsEditorKey] = useState(0)
  const { data: inheritedFormats } = useQuery({
    enabled: !!orgSlug && !!project.id,
    queryFn: ({ signal }) => getTagFormats(orgSlug, project.id, signal, true),
    queryKey: ['tagFormats', orgSlug, project.id, 'inherited'],
  })

  const invalidateProject = () => {
    queryClient.invalidateQueries({
      queryKey: ['project', orgSlug, project.id],
    })
  }

  const mutationErrorHandler = (label: string) => (error: unknown) => {
    toast.error(`Failed to ${label}: ${extractApiErrorDetail(error)}`)
  }

  const deleteMutation = useMutation({
    mutationFn: () => deleteProject(orgSlug, project.id, { deleteRepository }),
    onError: mutationErrorHandler('delete project'),
    onSuccess: (data) => {
      // Delete commits before the lifecycle dispatch runs, so a plugin
      // failure (e.g. the GitHub repo delete) does not roll back the
      // project removal -- surface it instead of swallowing.
      const failed = (data?.lifecycle_results ?? []).filter(
        (result) => result.status === 'failed',
      )
      if (failed.length > 0) {
        toast.warning(
          `Project deleted, but ${plural(failed.length, { one: '# integration', other: '# integrations' })} failed`,
          {
            description: (
              <ul className="mt-1 space-y-0.5">
                {failed.map((result) => (
                  <li key={result.plugin_id}>
                    <span className="font-medium">{result.plugin_slug}</span>:{' '}
                    {result.message ?? 'unknown error'}
                  </li>
                ))}
              </ul>
            ),
            duration: 10000,
          },
        )
      }
      // Also refreshes the projects graph, keyed under this prefix.
      queryClient.invalidateQueries({ queryKey: ['projects', orgSlug] })
      navigate('/')
    },
  })

  const archiveMutation = useMutation({
    mutationFn: (action: 'archive' | 'unarchive') =>
      action === 'unarchive'
        ? unarchiveProject(orgSlug, project.id)
        : archiveProject(orgSlug, project.id),
    onError: (error, action) =>
      mutationErrorHandler(
        action === 'unarchive' ? 'unarchive project' : 'archive project',
      )(error),
    onSuccess: async (data, action) => {
      const base =
        action === 'unarchive' ? 'Project restored' : 'Project archived'
      // The Imbi state change always succeeds here; per-plugin lifecycle
      // handlers (e.g. archiving the GitHub repo) can still fail without
      // rolling it back. Surface those failures so they are not silent.
      const failed = (data.lifecycle_results ?? []).filter(
        (result) => result.status === 'failed',
      )
      if (failed.length > 0) {
        toast.error(
          `${base}, but ${plural(failed.length, { one: '# integration', other: '# integrations' })} failed`,
          {
            description: (
              <ul className="mt-1 space-y-0.5">
                {failed.map((result) => (
                  <li key={result.plugin_id}>
                    <span className="font-medium">{result.plugin_slug}</span>:{' '}
                    {result.message ?? 'unknown error'}
                  </li>
                ))}
              </ul>
            ),
            duration: 10000,
          },
        )
      } else {
        toast.success(base)
      }
      setShowArchiveConfirm(false)
      invalidateProject()
      queryClient.invalidateQueries({ queryKey: ['projects', orgSlug] })
      // Archiving removes the dependency edges in both directions.
      // Cancel reads that started before the archive, so that they cannot
      // put the old edges back in the cache.
      await queryClient.cancelQueries({
        queryKey: ['project-relationships', orgSlug],
      })
      queryClient.invalidateQueries({
        queryKey: ['project-relationships', orgSlug],
      })
    },
  })

  const { data: projectPlugins = [] } = useQuery({
    enabled: !!orgSlug && !!project.id,
    queryFn: ({ signal }) => listProjectPlugins(orgSlug, project.id, signal),
    queryKey: ['projectPlugins', orgSlug, project.id],
  })

  // Whether any lifecycle plugin is assigned to the project (project-
  // level or via project type).  Drives the "Also delete the associated
  // repository" checkbox in the delete-project flow: when no lifecycle
  // plugin is present the checkbox is suppressed because there is no
  // remote to delete.
  const hasLifecyclePlugin = useMemo(
    () =>
      projectPlugins.some(
        (assignment) => assignment.plugin_type === 'lifecycle',
      ),
    [projectPlugins],
  )

  const lifecycleSync = useProjectLifecycleSync(orgSlug, project.id)

  const {
    data: linkDefs = [],
    isError: linkDefsError,
    isLoading: linkDefsLoading,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listLinkDefinitions(orgSlug, signal),
    queryKey: ['linkDefinitions', orgSlug],
  })

  return (
    <div className="space-y-6">
      {linkDefsLoading && (
        <Card>
          <CardContent>
            <p className="text-tertiary text-sm">Loading link definitions...</p>
          </CardContent>
        </Card>
      )}
      {linkDefsError && (
        <Card>
          <CardContent>
            <p className="text-sm text-red-600 dark:text-red-400">
              Failed to load link definitions.
            </p>
          </CardContent>
        </Card>
      )}
      {!linkDefsLoading && !linkDefsError && linkDefs.length > 0 && (
        <EditLinksCard
          integrationSlugs={
            new Set((project.services || []).map((s) => s.integration_slug))
          }
          linkDefs={linkDefs}
          links={project.links || {}}
          onPatch={(entries) => patch('/links', entries)}
        />
      )}

      <Card>
        <CardHeader>
          <CardTitle>Releases and deployments</CardTitle>
          <CardDescription className="text-secondary">
            How Imbi ships this project. By default the deployable or releasable
            flag of the project types decides which of the Deployments and
            Releases tabs shows; pick another option to override that for this
            project only.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-2">
          <Label htmlFor="delivery-mode">Delivery</Label>
          <Select
            disabled={pendingPaths.has('/delivery_mode')}
            onValueChange={(value) => {
              if (value !== deliveryMode) {
                void patch('/delivery_mode', value).catch(() => {
                  // The hook already toasts and rolls back.
                })
              }
            }}
            value={deliveryMode}
          >
            <SelectTrigger className="max-w-sm" id="delivery-mode">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {DELIVERY_MODE_OPTIONS.map((option) => (
                <SelectItem key={option.value} value={option.value}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {deliveryOption && (
            <p className="text-tertiary text-sm">
              {deliveryOption.description}
            </p>
          )}
          <VersionFormatsEditor
            disabled={pendingPaths.has('/tag_formats')}
            inherited={inheritedFormats}
            // Remount for another project too, so its rows are not kept.
            key={`${orgSlug}:${project.id}:${formatsEditorKey}`}
            onChange={(next) => {
              patch('/tag_formats', next)
                .then(() =>
                  queryClient.invalidateQueries({
                    queryKey: ['tagFormats', orgSlug, project.id],
                  }),
                )
                .catch(() => {
                  // The hook already toasts and rolls back the cache.
                  setFormatsEditorKey((k) => k + 1)
                })
            }}
            scope="project"
            value={project.tag_formats ?? []}
          />
        </CardContent>
      </Card>

      <IntegrationsCard orgSlug={orgSlug} projectId={project.id} />

      <ProjectPluginsSection orgSlug={orgSlug} projectId={project.id} />

      {hasLifecyclePlugin && (
        <Card>
          <CardHeader>
            <CardTitle>Sync lifecycle</CardTitle>
            <CardDescription className="text-secondary">
              Push this project&apos;s current state to its lifecycle remotes
              (e.g. create or update the PagerDuty service), re-running each
              lifecycle plugin&apos;s upsert.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Button
              disabled={lifecycleSync.isPending}
              onClick={() => lifecycleSync.mutate()}
              size="sm"
              variant="outline"
            >
              {lifecycleSync.isPending ? 'Syncing...' : 'Sync Lifecycle'}
            </Button>
          </CardContent>
        </Card>
      )}

      <Card className="border-amber-300">
        <CardHeader>
          <CardTitle>
            {isArchived ? 'Restore project' : 'Archive project'}
          </CardTitle>
          <CardDescription className="text-secondary">
            {isArchived
              ? 'This project is archived. Restoring will return it to the dashboard and search results.'
              : 'Archiving the project will hide it from the dashboard and search results and remove its dependency relationships. Other data is preserved and the project can be restored at any time.'}
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Button
            disabled={archiveMutation.isPending}
            onClick={() => {
              if (isArchived) {
                archiveMutation.mutate('unarchive')
              } else {
                setShowArchiveConfirm(true)
              }
            }}
            size="sm"
            variant="outline"
          >
            {archiveMutation.isPending
              ? isArchived
                ? 'Restoring...'
                : 'Archiving...'
              : isArchived
                ? 'Restore project'
                : 'Archive project'}
          </Button>
        </CardContent>
      </Card>

      <ConfirmDialog
        confirmLabel="Archive project"
        description={`Archiving ${project.slug} will hide it from the dashboard and search results until it is restored. It also removes every dependency relationship to and from the project. Restoring the project does not add them back.`}
        onCancel={() => setShowArchiveConfirm(false)}
        onConfirm={() => archiveMutation.mutate('archive')}
        open={showArchiveConfirm}
        title="Archive this project?"
      />

      <Card className="border-red-300">
        <CardHeader>
          <CardTitle>Delete project</CardTitle>
          <CardDescription className="text-secondary">
            This action will <strong>permanently delete</strong>{' '}
            <code
              className={
                'bg-secondary text-primary rounded px-1.5 py-0.5 font-mono text-sm'
              }
            >
              {project.slug}
            </code>{' '}
            immediately, removing the project and all associated data, including
            facts, operation logs, and documents. Are you absolutely sure?
          </CardDescription>
        </CardHeader>
        <CardContent>
          {!showDeleteConfirm ? (
            <Button
              disabled={!project.id}
              onClick={() => setShowDeleteConfirm(true)}
              size="sm"
              variant="destructive"
            >
              Delete Project
            </Button>
          ) : (
            <div className="space-y-3">
              <p className="text-secondary text-sm">
                Type{' '}
                <code
                  className={
                    'bg-secondary text-primary rounded px-1.5 py-0.5 font-mono text-sm'
                  }
                >
                  {project.slug}
                </code>{' '}
                to confirm deletion:
              </p>
              <Input
                className=""
                disabled={deleteMutation.isPending}
                onChange={(e) => setDeleteConfirmSlug(e.target.value)}
                placeholder={project.slug}
                value={deleteConfirmSlug}
              />
              {hasLifecyclePlugin ? (
                <label className="text-secondary flex items-center gap-2 text-sm">
                  <Checkbox
                    checked={deleteRepository}
                    disabled={deleteMutation.isPending}
                    onCheckedChange={(checked) =>
                      setDeleteRepository(checked === true)
                    }
                  />
                  <span>
                    Also delete the associated repository -- uncheck to keep the
                    remote in place after retiring the project.
                  </span>
                </label>
              ) : null}
              <div className="flex gap-2">
                <Button
                  disabled={
                    deleteConfirmSlug !== project.slug ||
                    deleteMutation.isPending
                  }
                  onClick={() => deleteMutation.mutate()}
                  size="sm"
                  variant="destructive"
                >
                  {deleteMutation.isPending ? 'Deleting...' : 'Confirm Delete'}
                </Button>
                <Button
                  disabled={deleteMutation.isPending}
                  onClick={() => {
                    setShowDeleteConfirm(false)
                    setDeleteConfirmSlug('')
                    setDeleteRepository(true)
                  }}
                  size="sm"
                  variant="outline"
                >
                  Cancel
                </Button>
              </div>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
