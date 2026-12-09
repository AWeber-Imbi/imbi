/* eslint-disable react-refresh/only-export-components */
import { createContext, useContext } from 'react'

import { Plus } from 'lucide-react'
import { createPortal } from 'react-dom'

import { Button } from '@/components/ui/button'

/**
 * The actions slot of the Settings page header, right of the title.
 * Undefined outside Settings; null until the header has rendered.
 */
export const SettingsActionsSlot = createContext<
  HTMLElement | null | undefined
>(undefined)

/**
 * The create button of a Settings page ("New team"), in the page header
 * as on the Automate pages. Outside Settings (a test, another page) it
 * renders in place.
 */
export function SettingsCreateButton({
  disabled,
  label,
  onClick,
}: {
  disabled?: boolean
  label: string
  /** Undefined (no create permission) shows no button. */
  onClick: (() => void) | undefined
}) {
  const slot = useContext(SettingsActionsSlot)
  if (!onClick) return null
  const button = (
    <Button disabled={disabled} onClick={onClick}>
      <Plus className="mr-2 size-4" />
      {label}
    </Button>
  )
  if (slot === undefined) return button
  return slot ? createPortal(button, slot) : null
}
