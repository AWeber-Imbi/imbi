/* eslint-disable react-refresh/only-export-components */
import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useState,
} from 'react'

import { storage } from '@/lib/storage'

/** The theme the user picked: one, or the system's. */
export type ThemeChoice = 'system' | Theme

type Theme = 'dark' | 'light'

const THEME_STORAGE_KEY = 'imbi-theme'

interface ThemeContextValue {
  /** The stored pick; 'system' when there is none. */
  choice: ThemeChoice
  isDarkMode: boolean
  setChoice: (choice: ThemeChoice) => void
  theme: Theme
  toggleTheme: () => void
}

const ThemeContext = createContext<null | ThemeContextValue>(null)

export function ThemeProvider({ children }: { children: ReactNode }) {
  // In state too, so a pick holds for the session when storage is blocked.
  const [choice, setChoiceState] = useState<ThemeChoice>(
    () => readStoredTheme() ?? 'system',
  )
  const [system, setSystem] = useState<Theme>(readSystemTheme)
  const theme = choice === 'system' ? system : choice

  useLayoutEffect(() => {
    const root = document.documentElement
    root.classList.toggle('dark', theme === 'dark')
  }, [theme])

  // Follow the OS preference; it shows when the choice is 'system'.
  useEffect(() => {
    const mq = window.matchMedia('(prefers-color-scheme: dark)')
    const handleChange = (e: MediaQueryListEvent) =>
      setSystem(e.matches ? 'dark' : 'light')
    mq.addEventListener('change', handleChange)
    return () => mq.removeEventListener('change', handleChange)
  }, [])

  const value = useMemo<ThemeContextValue>(() => {
    const setChoice = (next: ThemeChoice) => {
      if (next === 'system') storage.removeItem(THEME_STORAGE_KEY)
      else storage.setItem(THEME_STORAGE_KEY, next)
      setChoiceState(next)
    }
    return {
      choice,
      isDarkMode: theme === 'dark',
      setChoice,
      theme,
      toggleTheme: () => setChoice(theme === 'dark' ? 'light' : 'dark'),
    }
  }, [choice, theme])

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>
}

export function useTheme() {
  const context = useContext(ThemeContext)
  if (!context) {
    throw new Error('useTheme must be used within a ThemeProvider')
  }
  return context
}

function readStoredTheme(): null | Theme {
  const stored = storage.getItem(THEME_STORAGE_KEY)
  return stored === 'dark' || stored === 'light' ? stored : null
}

function readSystemTheme(): Theme {
  if (typeof window === 'undefined') return 'light'
  return window.matchMedia('(prefers-color-scheme: dark)').matches
    ? 'dark'
    : 'light'
}
