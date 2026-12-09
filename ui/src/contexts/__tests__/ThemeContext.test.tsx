import { act, renderHook } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ThemeProvider, useTheme } from '@/contexts/ThemeContext'

describe('ThemeProvider choice', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    document.documentElement.classList.remove('dark')
  })

  it('stores a pick, and System clears it to follow the OS', () => {
    const { result } = renderHook(() => useTheme(), { wrapper: ThemeProvider })
    // The setup mocks the OS as light.
    expect(result.current.choice).toBe('system')
    expect(result.current.theme).toBe('light')

    act(() => result.current.setChoice('dark'))
    expect(result.current.choice).toBe('dark')
    expect(localStorage.setItem).toHaveBeenCalledWith('imbi-theme', 'dark')
    expect(document.documentElement.classList.contains('dark')).toBe(true)

    act(() => result.current.setChoice('system'))
    expect(result.current.choice).toBe('system')
    expect(localStorage.removeItem).toHaveBeenCalledWith('imbi-theme')
    expect(document.documentElement.classList.contains('dark')).toBe(false)

    act(() => result.current.toggleTheme())
    expect(result.current.choice).toBe('dark')
  })
})
