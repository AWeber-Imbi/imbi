import { createContext, useContext } from 'react'

import { useAuth } from '@/hooks/useAuth'
import { hasPermission } from '@/hooks/useHasPermission'

/**
 * The organization whose prompts the prompt components show (ADR 0035).
 * ``null`` shows the default prompts of the installation.
 */
export const PromptOrgContext = createContext<null | string>(null)

export const usePromptOrg = () => useContext(PromptOrgContext)

/**
 * Whether the user holds a prompt permission where the API checks it: the
 * role in the prompt organization. Only an administrator changes a
 * default prompt (prompts.py `_DEFAULT_PROMPT_PERMISSIONS`).
 */
export function usePromptPermission(permission: string): boolean {
  const { user } = useAuth()
  const orgSlug = usePromptOrg()
  if (orgSlug === null) return user?.is_admin === true
  return hasPermission(user, permission, orgSlug)
}
