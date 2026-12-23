import { useState } from 'react'

import { Link } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { createProjectService } from '@/api/endpoints'
import { listErrorProviderProjects } from '@/api/errors'
import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'

interface Props {
  orgSlug: string
  projectId: string
  projectSettings: string
  projectSlug: string
  source: string
}

/** The picker that links the Imbi project to a project of the provider. */
export function LinkProject({
  orgSlug,
  projectId,
  projectSettings,
  projectSlug,
  source,
}: Props) {
  const canWrite = useHasPermission('project:write', orgSlug)
  const queryClient = useQueryClient()
  const [picked, setPicked] = useState('')
  const projects = useQuery({
    enabled: canWrite && !!source,
    queryFn: ({ signal }) =>
      listErrorProviderProjects(orgSlug, projectId, source, signal),
    queryKey: ['errorProviderProjects', orgSlug, projectId, source],
    retry: false,
  })
  const sameName = projects.data?.find((p) => p.id === projectSlug)
  const value = picked || sameName?.id || ''
  const save = useMutation({
    mutationFn: () =>
      createProjectService(orgSlug, projectId, {
        identifier: value,
        integration_slug: source,
      }),
    onError: (error) => toast.error(extractApiErrorDetail(error)),
    onSuccess: () => {
      for (const key of ['projectErrors', 'projectError', 'projectErrorEvent'])
        void queryClient.invalidateQueries({ queryKey: [key] })
      void queryClient.invalidateQueries({
        queryKey: ['project', orgSlug, projectId],
      })
    },
  })

  if (!canWrite)
    return (
      <p className="text-secondary text-sm">
        Ask someone with project:write to link the project.
      </p>
    )
  // No list: the provider has no one-to-one link, or the read failed.
  if (projects.isError || projects.data?.length === 0)
    return (
      <Button asChild>
        <Link to={projectSettings}>Open project settings</Link>
      </Button>
    )
  return (
    <>
      <Select onValueChange={setPicked} value={value}>
        <SelectTrigger aria-label="Provider project" className="w-64">
          <SelectValue
            placeholder={projects.data ? 'Choose a project' : 'Loading…'}
          />
        </SelectTrigger>
        <SelectContent>
          {projects.data?.map((p) => (
            <SelectItem key={p.id} value={p.id}>
              {p.name}
              {p.id === projectSlug ? ' (same name)' : ''}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <Button disabled={!value || save.isPending} onClick={() => save.mutate()}>
        Link project
      </Button>
    </>
  )
}
