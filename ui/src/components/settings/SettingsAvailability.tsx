import { useState } from 'react'

import { Plus, Trash2 } from 'lucide-react'
import { toast } from 'sonner'

import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group'
import { usePreference } from '@/hooks/usePreference'
import { extractApiErrorDetail } from '@/lib/apiError'
import { type Availability, parseAvailability } from '@/lib/availability'
import { TIMEZONES } from '@/lib/timezones'

import { SettingRow, SettingsCard, SettingsHeading } from './SettingsSection'

const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']

/** Settings › Personal › Availability: working hours and time off. */
export function SettingsAvailability() {
  const { isLoaded, update, value } = usePreference(
    'availability',
    parseAvailability,
  )
  // Only the fields edited here. A save applies them to the stored
  // value, so a retry after a 409 keeps the fields changed elsewhere. An
  // edited time off list replaces the stored list.
  const [draft, setDraft] = useState<null | Partial<Availability>>(null)
  const [saving, setSaving] = useState(false)
  const shown = { ...value, ...draft }
  const change = (fields: Partial<Availability>) =>
    setDraft({ ...draft, ...fields })
  const save = async () => {
    if (!draft) return
    setSaving(true)
    try {
      await update((stored) => ({ ...stored, ...draft }))
      setDraft(null)
      toast.success('Availability saved')
    } catch (err) {
      toast.error(extractApiErrorDetail(err))
    } finally {
      setSaving(false)
    }
  }
  const offs = shown.time_off
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault()
        void save()
      }}
    >
      {/* No edits before the stored value is read, or while a save runs:
          the save would drop them. */}
      <fieldset
        className="flex max-w-[1040px] flex-col gap-5"
        disabled={!isLoaded || saving}
      >
        <SettingsCard>
          <div className="px-6 pt-6">
            <SettingsHeading
              description="The PM agent prefers people who work now when it gives out tickets. Agents work at all hours."
              title="Working hours"
            />
          </div>
          <SettingRow
            className="pt-4"
            description="An IANA time zone, such as America/New_York."
            htmlFor="availability-timezone"
            label="Time zone"
          >
            <Input
              className="w-56"
              id="availability-timezone"
              list="availability-timezones"
              onChange={(e) => change({ timezone: e.target.value })}
              required
              value={shown.timezone}
            />
            <datalist id="availability-timezones">
              {TIMEZONES.map((z) => (
                <option key={z} value={z} />
              ))}
            </datalist>
          </SettingRow>
          <SettingRow
            className="pt-4"
            description="Click a day to turn it on or off."
            label="Work days"
          >
            <ToggleGroup
              aria-label="Work days"
              onValueChange={(v: string[]) => change({ days: v.map(Number) })}
              type="multiple"
              value={shown.days.map(String)}
              variant="outline"
            >
              {DAYS.map((d, i) => (
                <ToggleGroupItem key={d} value={String(i + 1)}>
                  {d}
                </ToggleGroupItem>
              ))}
            </ToggleGroup>
          </SettingRow>
          <SettingRow
            className="pt-4 pb-5"
            description="In your time zone."
            label="Hours"
          >
            <div className="flex items-center gap-2">
              <Input
                aria-label="Start"
                className="w-32"
                onChange={(e) => change({ start: e.target.value })}
                required
                type="time"
                value={shown.start.slice(0, 5)}
              />
              <span className="text-tertiary">to</span>
              <Input
                aria-label="End"
                className="w-32"
                onChange={(e) => change({ end: e.target.value })}
                required
                type="time"
                value={shown.end.slice(0, 5)}
              />
            </div>
          </SettingRow>
        </SettingsCard>

        <SettingsCard className="flex flex-col gap-4 p-6">
          <SettingsHeading
            description="Days off, from the start to the end, with both. While you are off, Imbi refuses each ticket that the PM agent gives you."
            title="Time off"
          />
          {offs.length === 0 && (
            <p className="text-tertiary text-sm">No time off.</p>
          )}
          {offs.map((off, i) => (
            <div className="flex items-center gap-2" key={i}>
              <Input
                aria-label={`Time off ${i + 1} start`}
                className="w-44"
                onChange={(e) =>
                  change({
                    time_off: offs.map((o, j) =>
                      j === i ? { ...o, start: e.target.value } : o,
                    ),
                  })
                }
                required
                type="date"
                value={off.start}
              />
              <span className="text-tertiary">to</span>
              <Input
                aria-label={`Time off ${i + 1} end`}
                className="w-44"
                min={off.start}
                onChange={(e) =>
                  change({
                    time_off: offs.map((o, j) =>
                      j === i ? { ...o, end: e.target.value } : o,
                    ),
                  })
                }
                required
                type="date"
                value={off.end}
              />
              <Button
                aria-label={`Remove time off ${i + 1}`}
                onClick={() =>
                  change({ time_off: offs.filter((_, j) => j !== i) })
                }
                size="icon"
                type="button"
                variant="ghost"
              >
                <Trash2 />
              </Button>
            </div>
          ))}
          <div>
            <Button
              onClick={() =>
                change({ time_off: [...offs, { end: '', start: '' }] })
              }
              size="sm"
              type="button"
              variant="outline"
            >
              <Plus />
              Add time off
            </Button>
          </div>
        </SettingsCard>

        <div className="flex gap-2">
          <Button disabled={!draft} type="submit">
            Save
          </Button>
          {draft && (
            <Button
              onClick={() => setDraft(null)}
              type="button"
              variant="ghost"
            >
              Cancel
            </Button>
          )}
        </div>
      </fieldset>
    </form>
  )
}
