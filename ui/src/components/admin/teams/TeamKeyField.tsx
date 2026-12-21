import { getTeamKey, setTeamKey } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useTeamSetting } from '@/hooks/useTeamSetting'
import { queryKeys } from '@/lib/queryKeys'

/** The prefix of the ids of the team's new tickets (ADR 0041). */
export function TeamKeyField({
  orgSlug,
  teamSlug,
}: {
  orgSlug: string
  teamSlug: string
}) {
  const { canUpdate, data, draft, isError, refetch, save, setDraft } =
    useTeamSetting({
      get: (signal) => getTeamKey(orgSlug, teamSlug, signal),
      orgSlug,
      queryKey: queryKeys.teamKey(orgSlug, teamSlug),
      set: (key: null | string) => setTeamKey(orgSlug, teamSlug, key),
    })
  if (!data) {
    return isError ? (
      <p className="text-danger flex items-center gap-2 text-xs">
        Could not load the key.
        <Button onClick={() => void refetch()} size="sm" variant="ghost">
          Retry
        </Button>
      </p>
    ) : null
  }
  if (data.locked || !canUpdate) {
    return (
      <>
        <div className="text-primary font-mono">{data.key ?? '—'}</div>
        {data.locked && (
          <p className="text-tertiary mt-1 text-xs">
            Tickets use this key, so it cannot change.
          </p>
        )}
      </>
    )
  }
  const value = (draft ?? data.key ?? '').trim().toUpperCase()
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault()
        save.mutate(value || null)
      }}
    >
      <div className="flex gap-2">
        <Input
          aria-label="Ticket key"
          className="w-40 font-mono uppercase"
          disabled={save.isPending}
          maxLength={10}
          onChange={(e) => setDraft(e.target.value)}
          pattern="[A-Za-z][A-Za-z0-9]+"
          title="2 to 10 letters and digits. The first is a letter."
          value={draft ?? data.key ?? ''}
        />
        <Button
          disabled={save.isPending || value === (data.key ?? '')}
          type="submit"
          variant="outline"
        >
          Save
        </Button>
      </div>
      <p className="text-tertiary mt-1 text-xs">
        The start of the ids of new tickets, such as {value || 'CSLEAD'}-12. It
        cannot change after the first ticket. Do not use the key of a project in
        another tracker, such as Jira.
      </p>
    </form>
  )
}
