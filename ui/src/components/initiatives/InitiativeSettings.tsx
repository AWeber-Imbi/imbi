import { useState } from 'react'

import { useNavigate } from 'react-router-dom'

import {
  addInitiativeDependency,
  patchInitiative,
  removeInitiativeDependency,
} from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { useHasPermission } from '@/hooks/useHasPermission'
import { buildDiffPatch } from '@/lib/json-patch'
import type { Initiative, PatchOperation } from '@/types'

import {
  initiativePath,
  useInitiativeMutation,
  useInitiatives,
} from './initiativeData'
import { InitiativeForm } from './InitiativeForm'
import { ChipsPicker } from './parts'

/** Change the fields of an initiative, and what it waits on. */
export function InitiativeSettings({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const navigate = useNavigate()
  const [saved, setSaved] = useState(initiative)
  const save = useInitiativeMutation(orgSlug, (operations: PatchOperation[]) =>
    patchInitiative(orgSlug, initiative.key, operations),
  )
  return (
    <div className="flex max-w-3xl flex-col gap-6">
      <Card className="p-5">
        <InitiativeForm
          footer={(ready) => (
            <div className="flex justify-end">
              <Button disabled={!ready || save.isPending} type="submit">
                {save.isPending ? 'Saving…' : 'Save changes'}
              </Button>
            </div>
          )}
          initiative={saved}
          // A saved change opens the form again from the saved values.
          key={saved.updated_at}
          onSubmit={(draft, before) =>
            save.mutate(buildDiffPatch(before, draft), {
              onSuccess: (next) => {
                setSaved(next)
                // A new key is a new address.
                if (next.key !== initiative.key)
                  navigate(initiativePath(next.key, 'settings'), {
                    replace: true,
                  })
              },
            })
          }
          orgSlug={orgSlug}
        />
      </Card>
      <WaitsOn initiative={initiative} orgSlug={orgSlug} />
    </div>
  )
}

function WaitsOn({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const canWrite = useHasPermission('initiative:write', orgSlug)
  const { data: all = [] } = useInitiatives(orgSlug)
  const value = initiative.depends_on.map((i) => i.key)
  const change = useInitiativeMutation(orgSlug, (next: string[]) => {
    const added = next.find((key) => !value.includes(key))
    const removed = value.find((key) => !next.includes(key))
    return added
      ? addInitiativeDependency(orgSlug, initiative.key, added)
      : removeInitiativeDependency(orgSlug, initiative.key, removed ?? '')
  })
  return (
    <Card className="flex flex-col gap-2 p-5">
      <label className="text-sm font-medium text-primary" htmlFor="waits-on">
        Waits on
      </label>
      <p className="text-[12.5px] text-tertiary">
        Until these are done, the PM agent makes no implementation tickets for
        this initiative.
      </p>
      <ChipsPicker
        disabled={!canWrite || change.isPending}
        id="waits-on"
        onChange={(next) => change.mutate(next)}
        options={all
          .filter((i) => i.key !== initiative.key)
          .map((i) => ({ label: `${i.name} (${i.key})`, value: i.key }))}
        placeholder="Add an initiative"
        value={value}
      />
    </Card>
  )
}
