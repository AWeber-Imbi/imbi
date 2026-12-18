import { useQuery } from '@tanstack/react-query'

import { listEgressDestinations } from '@/api/endpoints'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import { queryKeys } from '@/lib/queryKeys'

import { type SettingsDraft } from './agentDraft'
import { ClaudeSettingsSection } from './ClaudeSettingsSection'
import { Field } from './OverviewTab'

interface SettingsTabProps {
  errors: Record<string, string>
  onChange: (settings: SettingsDraft) => void
  orgSlug: string
  value: SettingsDraft
}

/**
 * Operational limits (an empty field means no limit) and the agent's
 * Claude Code settings.
 */
export function SettingsTab({
  errors,
  onChange,
  orgSlug,
  value,
}: SettingsTabProps) {
  const set = (patch: Partial<SettingsDraft>) =>
    onChange({ ...value, ...patch })
  return (
    <div className="flex flex-col gap-4">
      <div className="grid grid-cols-3 gap-4">
        <Field
          error={errors.monthlyCostCap}
          help="Advisory only. Spend is not enforced yet."
          htmlFor="agent-cost-cap"
          label="Monthly cost cap"
        >
          <Input
            id="agent-cost-cap"
            inputMode="decimal"
            onChange={(e) => set({ monthlyCostCap: e.target.value })}
            placeholder="No cap"
            value={value.monthlyCostCap}
          />
        </Field>
        <Field
          error={errors.taskBudget}
          help="The default hard budget of each task. A task can only lower it."
          htmlFor="agent-task-budget"
          label="Task budget"
        >
          <Input
            id="agent-task-budget"
            inputMode="decimal"
            onChange={(e) => set({ taskBudget: e.target.value })}
            placeholder="No budget"
            value={value.taskBudget}
          />
        </Field>
        <Field
          error={errors.maxConcurrentTasks}
          htmlFor="agent-max-tasks"
          label="Max concurrent tasks"
        >
          <Input
            id="agent-max-tasks"
            inputMode="numeric"
            onChange={(e) => set({ maxConcurrentTasks: e.target.value })}
            placeholder="No limit"
            value={value.maxConcurrentTasks}
          />
        </Field>
        <Field
          error={errors.taskTimeout}
          help="For example 30m or 2h. A number with no unit is minutes."
          htmlFor="agent-timeout"
          label="Task timeout"
        >
          <Input
            id="agent-timeout"
            onChange={(e) => set({ taskTimeout: e.target.value })}
            placeholder="No limit"
            value={value.taskTimeout}
          />
        </Field>
        <Field
          error={errors.requiredLabels}
          help="Used only to select a harness runner. A runner needs every label to run the tasks of this agent. Separate labels with commas."
          htmlFor="agent-runner-labels"
          label="Required runner labels"
        >
          <Input
            id="agent-runner-labels"
            onChange={(e) => set({ requiredLabels: e.target.value })}
            placeholder="Any runner"
            value={value.requiredLabels}
          />
        </Field>
        <Field
          error={errors.responseSla}
          help="How long a request may wait on the person on the ticket before it goes to a team Slack channel. For example 4h, 1d or 1h30m."
          htmlFor="agent-sla"
          label="Human response SLA"
        >
          <Input
            id="agent-sla"
            onChange={(e) => set({ responseSla: e.target.value })}
            placeholder="No SLA"
            value={value.responseSla}
          />
        </Field>
      </div>
      <EgressField
        onChange={(egressDestinations) => set({ egressDestinations })}
        orgSlug={orgSlug}
        value={value.egressDestinations}
      />
      <MemoryField
        onChange={(memory) => set({ memory })}
        value={value.memory}
      />
      <ClaudeSettingsSection
        error={errors.claudeSettings}
        onChange={onChange}
        orgSlug={orgSlug}
        value={value}
      />
    </div>
  )
}

/**
 * The egress destinations that the agent's runner pods may reach, in
 * addition to the global ones. A selected slug that the organization
 * can no longer use stays listed so that it can be removed.
 */
function EgressField({
  onChange,
  orgSlug,
  value,
}: {
  onChange: (slugs: string[]) => void
  orgSlug: string
  value: string[]
}) {
  const destinations = useQuery({
    queryFn: ({ signal }) => listEgressDestinations(orgSlug, signal),
    queryKey: queryKeys.egressDestinations(orgSlug),
  })
  // A global destination goes to every chain; an agent cannot select it.
  const known = (destinations.data ?? []).filter((d) => !d.global)
  // Only a loaded list shows that a selected slug is not available.
  const unknownName = (slug: string) => {
    if (destinations.isSuccess) return 'Not available'
    return destinations.isLoading ? 'Loading…' : slug
  }
  const options = [
    ...known.map((d) => ({ name: d.name, slug: d.slug })),
    ...value
      .filter((slug) => !known.some((d) => d.slug === slug))
      .map((slug) => ({ name: unknownName(slug), slug })),
  ]
  return (
    <Field
      error={
        destinations.error ? 'Failed to load egress destinations' : undefined
      }
      help="Internal networks that the runner pods of this agent may reach. Global destinations apply to every agent."
      label="Egress destinations"
    >
      {options.length === 0 ? (
        <p className="text-tertiary text-sm">
          {destinations.isLoading ? 'Loading…' : 'No destinations available.'}
        </p>
      ) : (
        <div className="flex flex-wrap gap-x-6 gap-y-2">
          {options.map((o) => (
            <label className="flex items-center gap-2 text-sm" key={o.slug}>
              <Checkbox
                checked={value.includes(o.slug)}
                onCheckedChange={(on) =>
                  onChange(
                    on ? [...value, o.slug] : value.filter((s) => s !== o.slug),
                  )
                }
              />
              {o.name}
              <span className="text-tertiary font-mono text-xs">{o.slug}</span>
            </label>
          ))}
        </div>
      )}
    </Field>
  )
}

/**
 * Agent memory (ADR 0036). The agent always reads the folders of its
 * ticket and its own folder; these fields add more.
 */
function MemoryField({
  onChange,
  value,
}: {
  onChange: (memory: SettingsDraft['memory']) => void
  value: SettingsDraft['memory']
}) {
  return (
    <Field
      help="The agent reads the memory of the people, projects and teams of its ticket, of the organization and of itself, and writes to its own folder. Turning memory on or adding a folder to read needs memory:read; adding a folder to write needs memory:read and memory:write."
      htmlFor="agent-memory"
      label="Memory"
    >
      <div className="flex flex-col gap-3">
        <label className="flex items-center gap-2 text-sm">
          <Switch
            checked={value.enabled}
            id="agent-memory"
            onCheckedChange={(enabled) => onChange({ ...value, enabled })}
          />
          Remember between tickets
        </label>
        {value.enabled && (
          <div className="grid grid-cols-2 gap-4">
            <Textarea
              aria-label="More folders to read"
              className="font-mono text-sm"
              onChange={(e) => onChange({ ...value, read: e.target.value })}
              placeholder={'More folders to read, one on each line\nprojects/'}
              value={value.read}
            />
            <Textarea
              aria-label="Folders to write"
              className="font-mono text-sm"
              onChange={(e) => onChange({ ...value, write: e.target.value })}
              placeholder={
                'Folders to write, one on each line\nprojects/billing-api/'
              }
              value={value.write}
            />
          </div>
        )}
      </div>
    </Field>
  )
}
