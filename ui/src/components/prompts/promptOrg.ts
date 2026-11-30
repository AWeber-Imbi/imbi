import { createContext, useContext } from 'react'

/**
 * The organization whose prompts the prompt components show (ADR 0035).
 * ``null`` shows the default prompts of the installation.
 */
export const PromptOrgContext = createContext<null | string>(null)

export const usePromptOrg = () => useContext(PromptOrgContext)
