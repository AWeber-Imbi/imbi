import type { ReactNode } from 'react'

import { Monitor, Moon, Sun } from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { StatusBadge } from '@/components/ui/status-badge'
import { type ThemeChoice, useTheme } from '@/contexts/ThemeContext'
import { type UiPreferences, useUiPreferences } from '@/hooks/useUiPreferences'
import { radioGroupKeyDown } from '@/lib/radioGroup'
import { cn } from '@/lib/utils'

import { SettingRow, SettingsCard, SettingsHeading } from './SettingsSection'

/** Settings › Personal › Appearance: navigation layout, theme, accessibility. */
export function SettingsAppearance() {
  const { prefs, set } = useUiPreferences()
  const { choice, setChoice } = useTheme()
  return (
    <div className="flex max-w-[1040px] flex-col gap-5">
      <SettingsCard className="flex flex-col gap-[18px] p-6">
        <SettingsHeading
          description="Where the primary navigation lives. Settings, search and the shortcut bar move with it."
          title="Navigation layout"
        />
        <div
          aria-label="Navigation layout"
          className="grid grid-cols-1 gap-4 md:grid-cols-2"
          onKeyDown={radioGroupKeyDown}
          role="radiogroup"
        >
          {LAYOUTS.map((l) => {
            const on = l.nav === prefs.nav
            return (
              <button
                aria-checked={on}
                className={cn(
                  'bg-primary rounded-xl p-3 text-left',
                  on
                    ? 'border-action border-[1.5px]'
                    : 'border-secondary border-[0.5px]',
                )}
                key={l.nav}
                onClick={() => set({ nav: l.nav })}
                role="radio"
                type="button"
              >
                <div
                  aria-hidden="true"
                  className="border-tertiary bg-tertiary flex h-[108px] overflow-hidden rounded-lg border-[0.5px]"
                >
                  {l.preview}
                </div>
                <div className="mt-2.5 flex items-center justify-between gap-2">
                  <span>
                    <span className="text-primary block text-[15px] font-medium">
                      {l.label}
                    </span>
                    <span className="text-tertiary block text-[13.5px]">
                      {l.description}
                    </span>
                  </span>
                  {on && <Badge variant="accent">Current</Badge>}
                </div>
              </button>
            )
          })}
        </div>
      </SettingsCard>

      <SettingsCard className="flex flex-wrap items-center justify-between gap-6 p-6">
        <div className="min-w-0 flex-[1_1_360px]">
          <SettingsHeading
            description="System follows your operating system and switches with it."
            title="Theme"
          />
        </div>
        <SegmentedControl
          ariaLabel="Theme"
          onValueChange={(v) => setChoice(v as ThemeChoice)}
          value={choice}
        >
          <SegmentedControlItem value="light">
            <Sun className="size-3.5" />
            Light
          </SegmentedControlItem>
          <SegmentedControlItem value="dark">
            <Moon className="size-3.5" />
            Dark
          </SegmentedControlItem>
          <SegmentedControlItem value="system">
            <Monitor className="size-3.5" />
            System
          </SegmentedControlItem>
        </SegmentedControl>
      </SettingsCard>

      <SettingsCard>
        <div className="px-6 pt-6">
          <SettingsHeading title="Accessibility" />
        </div>
        <SettingRow
          className="pt-4 pb-5"
          description="Red/green safe (protanopia, deuteranopia) or Blue/yellow safe (tritanopia) changes the status colors. Your browser cannot detect color vision, so set it here."
          label="Color vision"
        >
          <SegmentedControl
            ariaLabel="Color vision"
            onValueChange={(v) =>
              set({ color_vision: v as UiPreferences['color_vision'] })
            }
            value={prefs.color_vision}
          >
            <SegmentedControlItem value="default">Default</SegmentedControlItem>
            <SegmentedControlItem value="red_green">
              Red/green safe
            </SegmentedControlItem>
            <SegmentedControlItem value="blue_yellow">
              Blue/yellow safe
            </SegmentedControlItem>
          </SegmentedControl>
        </SettingRow>
        <div className="border-tertiary bg-tertiary flex flex-wrap items-center gap-2.5 rounded-b-lg border-t px-6 py-3.5">
          <span className="text-tertiary mr-1.5 text-[13px] font-medium tracking-wide">
            PREVIEW
          </span>
          <StatusBadge status="success">Healthy</StatusBadge>
          <StatusBadge status="warning">Degraded</StatusBadge>
          <StatusBadge status="danger">Failed</StatusBadge>
        </div>
      </SettingsCard>
    </div>
  )
}

// The layout previews: shapes only, in the theme's colors.

function Bar({ className }: { className?: string }) {
  return (
    <span
      className={cn('rounded-sm bg-[var(--ds-border-secondary)]', className)}
    />
  )
}

function Logo() {
  return <span className="bg-amber-border size-2 rounded-[2px]" />
}

function Page({ height }: { height: string }) {
  return (
    <div className="flex flex-1 flex-col gap-1.5 p-2.5">
      <Bar className="h-1.5 w-2/5" />
      <span
        className={cn(
          'border-tertiary bg-primary rounded border-[0.5px]',
          height,
        )}
      />
    </div>
  )
}

function SidePreview() {
  return (
    <>
      <div className="border-tertiary bg-primary flex w-[52px] flex-col gap-1.5 border-r-[0.5px] p-2">
        <Logo />
        <span className="border-secondary h-[7px] rounded-[3px] border-[0.5px]" />
        <Bar className="h-1 w-4/5" />
        <Bar className="h-1 w-4/5" />
        <Bar className="h-1 w-4/5" />
      </div>
      <div className="flex flex-1 flex-col">
        <div className="border-tertiary bg-primary h-2 border-b-[0.5px]" />
        <Page height="h-14" />
      </div>
    </>
  )
}

function TopPreview() {
  return (
    <div className="flex flex-1 flex-col">
      <div className="border-tertiary bg-primary flex h-4 items-center gap-[5px] border-b-[0.5px] px-2">
        <Logo />
        <Bar className="h-1 w-[22px]" />
        <Bar className="h-1 w-[22px]" />
        <Bar className="h-1 w-[22px]" />
        <span className="border-secondary ml-auto h-[7px] w-[46px] rounded-[3px] border-[0.5px]" />
      </div>
      <div className="border-tertiary bg-primary h-2 border-b-[0.5px]" />
      <Page height="h-10" />
    </div>
  )
}

const LAYOUTS: {
  description: string
  label: string
  nav: UiPreferences['nav']
  preview: ReactNode
}[] = [
  {
    description: 'Zones across the top. Most content width.',
    label: 'Top bar',
    nav: 'top',
    preview: <TopPreview />,
  },
  {
    description: 'Zones stacked on the left. More vertical room per zone.',
    label: 'Sidebar',
    nav: 'side',
    preview: <SidePreview />,
  },
]
