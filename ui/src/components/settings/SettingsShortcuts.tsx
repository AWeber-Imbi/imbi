import { Plus } from 'lucide-react'

import { YourShortcuts } from '@/components/shortcuts/CustomizeShortcuts'
import { useShortcuts } from '@/components/shortcuts/ShortcutsContext'
import { Button } from '@/components/ui/button'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Switch } from '@/components/ui/switch'
import { MAX_SHORTCUTS, type ShortcutPrefs } from '@/lib/shortcuts'
import { cn } from '@/lib/utils'

import { SettingRow, SettingsCard, SettingsHeading } from './SettingsSection'

/** Settings › Personal › Shortcuts: the shortcut bar and its pins. */
export function SettingsShortcuts() {
  const shortcuts = useShortcuts()
  // The shortcuts are per organization; the shell provides them.
  if (!shortcuts) {
    return (
      <p className="text-tertiary py-12 text-center">
        Select an organization to manage shortcuts.
      </p>
    )
  }
  const { items, mode, visible } = shortcuts.prefs
  return (
    <div className="flex max-w-[1040px] flex-col gap-5">
      <SettingsCard>
        <div className="px-6 pt-6 pb-1">
          <SettingsHeading
            description="The strip under the header. Pin the pages you open most."
            title="Shortcut bar"
          />
        </div>
        <SettingRow
          className="py-4"
          description="Hide it to give the page back 40px."
          htmlFor="settings-shortcut-bar"
          label="Show shortcut bar"
        >
          <Switch
            checked={visible}
            id="settings-shortcut-bar"
            onCheckedChange={shortcuts.setVisible}
          />
        </SettingRow>
        <SettingRow
          className={cn(
            'border-tertiary border-t pt-4 pb-5',
            !visible && 'opacity-45',
          )}
          description="Icon only fits more shortcuts. Names show on hover."
          label="Display"
        >
          <SegmentedControl
            ariaLabel="Shortcut display"
            onValueChange={(v) => shortcuts.setMode(v as ShortcutPrefs['mode'])}
            value={mode}
          >
            <SegmentedControlItem value="label">
              Icon + label
            </SegmentedControlItem>
            <SegmentedControlItem value="icon">Icon only</SegmentedControlItem>
          </SegmentedControl>
        </SettingRow>
      </SettingsCard>

      <SettingsCard className={cn(!visible && 'opacity-45')}>
        <div className="flex flex-wrap items-center justify-between gap-6 px-6 pt-6">
          <SettingsHeading
            description={`${items.length} of ${MAX_SHORTCUTS}. Drag to reorder. Any page, project or saved view can be pinned.`}
            title="Pinned"
          />
          <div className="flex gap-2">
            <Button onClick={shortcuts.reset} size="sm" variant="ghost">
              Reset to defaults
            </Button>
            <Button
              onClick={() => shortcuts.customize(true)}
              size="sm"
              variant="outline"
            >
              <Plus />
              Add shortcut
            </Button>
          </div>
        </div>
        <YourShortcuts heading={false} shortcuts={shortcuts} />
      </SettingsCard>
    </div>
  )
}
