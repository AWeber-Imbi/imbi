import { useState } from 'react'

import { useNavigate } from 'react-router-dom'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  createSwarmSource,
  type SourceTest,
  testSwarmSource,
} from '@/api/swarmSources'
import { useAgentList } from '@/components/agents/agentQueries'
import { agentsPath } from '@/components/agents/agentsNav'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useTeams } from '@/hooks/useOrgResources'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'

import { shortSha } from './shortSha'

const EMPTY = {
  agent: '',
  name: '',
  owner_team: '',
  path: '',
  ref: '',
  repository_url: '',
}

/** The "Add source" dialog of design 6, with "Test". */
export function AddSourceDialog({
  onClose,
  orgSlug,
}: {
  onClose: () => void
  orgSlug: string
}) {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const teams = useTeams(orgSlug)
  // useAgentList does not call the API without agent:read.
  const canReadAgents = useHasPermission('agent:read', orgSlug)
  const agents = useAgentList(orgSlug)
  const [form, setForm] = useState(EMPTY)
  // A test result, with the organization and location that it is for.
  const [result, setResult] = useState<null | {
    key: string
    test: SourceTest
  }>(null)
  const set = (patch: Partial<typeof EMPTY>) =>
    setForm((f) => ({ ...f, ...patch }))
  const location = {
    path: form.path,
    ref: form.ref || null,
    repository_url: form.repository_url,
  }
  const key = JSON.stringify([orgSlug, location])
  const tested = result?.key === key ? result.test : null
  const test = useMutation({
    mutationFn: ({ loc, org }: { loc: typeof location; org: string }) =>
      testSwarmSource(org, loc),
    onError: (err) => toast.error(extractApiErrorDetail(err)),
    onSuccess: (found, { loc, org }) =>
      setResult({ key: JSON.stringify([org, loc]), test: found }),
  })
  const create = useMutation({
    mutationFn: () =>
      createSwarmSource(orgSlug, {
        ...location,
        agent: form.agent,
        name: form.name,
        owner_team: form.owner_team,
      }),
    onError: (err) => toast.error(extractApiErrorDetail(err)),
    onSuccess: (row) => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.swarmSources(orgSlug),
      })
      if (row.sync_error) toast.error(`The sync failed: ${row.sync_error}`)
    },
  })
  const ready =
    form.name && form.repository_url && form.owner_team && form.agent
  // A failed lookup with no data leaves a selector empty.
  const failed = [
    { label: 'teams', query: teams },
    ...(canReadAgents ? [{ label: 'agents', query: agents }] : []),
  ].filter(({ query }) => query.isError && !query.data)

  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent className="max-h-[calc(100vh-48px)] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>Add source</DialogTitle>
        </DialogHeader>
        <form
          className="flex flex-col gap-3"
          id="add-swarm-source"
          onSubmit={(e) => {
            e.preventDefault()
            // A per-call callback: it does not run after the dialog closes.
            create.mutate(undefined, {
              onSuccess: (row) =>
                navigate(agentsPath('swarm-sources', row.slug)),
            })
          }}
        >
          <FormField htmlFor="source-name" label="Name">
            <Input
              id="source-name"
              onChange={(e) => set({ name: e.target.value })}
              placeholder="Imbi workflows"
              required
              value={form.name}
            />
          </FormField>
          <FormField htmlFor="source-url" label="Repository URL">
            <Input
              id="source-url"
              onChange={(e) => set({ repository_url: e.target.value })}
              placeholder="https://github.com/aweber/imbi-workflows"
              required
              value={form.repository_url}
            />
          </FormField>
          <div className="grid grid-cols-2 gap-3">
            <FormField
              description="Empty: the default branch"
              htmlFor="source-ref"
              label="Ref"
            >
              <Input
                id="source-ref"
                onChange={(e) => set({ ref: e.target.value })}
                placeholder="main"
                value={form.ref}
              />
            </FormField>
            <FormField
              description="The directory of the swarm directories"
              htmlFor="source-path"
              label="Path"
            >
              <Input
                id="source-path"
                onChange={(e) => set({ path: e.target.value })}
                placeholder="workflows"
                value={form.path}
              />
            </FormField>
          </div>
          <div className="grid grid-cols-2 gap-3">
            <FormField label="Owner team">
              <Select
                onValueChange={(owner_team) => set({ owner_team })}
                value={form.owner_team}
              >
                <SelectTrigger aria-label="Owner team" aria-required="true">
                  <SelectValue placeholder="Select a team" />
                </SelectTrigger>
                <SelectContent>
                  {(teams.data ?? []).map((t) => (
                    <SelectItem key={t.slug} value={t.slug}>
                      {t.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
            <FormField
              description={
                canReadAgents
                  ? undefined
                  : 'This needs the agent:read permission'
              }
              label="Agent"
            >
              <Select
                disabled={!canReadAgents}
                onValueChange={(agent) => set({ agent })}
                value={form.agent}
              >
                <SelectTrigger aria-label="Agent" aria-required="true">
                  <SelectValue placeholder="Select an agent" />
                </SelectTrigger>
                <SelectContent>
                  {(agents.data ?? []).map((a) => (
                    <SelectItem key={a.slug} value={a.slug}>
                      {a.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
          </div>
          {failed.map(({ label, query }) => (
            <Alert key={label} variant="danger">
              <div className="flex flex-1 items-center justify-between gap-3">
                <span>
                  Cannot load the {label}: {extractApiErrorDetail(query.error)}
                </span>
                <Button
                  onClick={() => void query.refetch()}
                  size="sm"
                  type="button"
                  variant="outline"
                >
                  Retry
                </Button>
              </div>
            </Alert>
          ))}
          <Alert variant="warning">
            A source is trusted. A person who can merge to the repository can
            change what runs in each selected repository, after a person
            activates the new version.
          </Alert>
          {tested && (
            <div className="border-tertiary rounded border text-xs">
              <div className="border-tertiary text-secondary border-b px-3 py-1.5">
                {tested.directories.length} directories at{' '}
                {shortSha(tested.head_sha)}
              </div>
              <div
                className="divide-tertiary max-h-48 divide-y overflow-auto"
                role="list"
              >
                {tested.directories.map((d) => (
                  <div className="px-3 py-1.5" key={d.path} role="listitem">
                    <span className="font-mono">{d.path}</span>{' '}
                    {d.errors.length ? (
                      d.errors.map((error) => (
                        <div className="text-danger font-mono" key={error}>
                          {error}
                        </div>
                      ))
                    ) : (
                      <span className="text-success">valid</span>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}
        </form>
        <DialogFooter>
          <Button
            disabled={!form.repository_url || test.isPending}
            onClick={() => test.mutate({ loc: location, org: orgSlug })}
            variant="outline"
          >
            {test.isPending ? 'Testing…' : 'Test'}
          </Button>
          <Button
            disabled={!ready || create.isPending}
            form="add-swarm-source"
            type="submit"
          >
            {create.isPending ? 'Adding…' : 'Add source'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
