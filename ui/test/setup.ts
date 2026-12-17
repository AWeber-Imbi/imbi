import '@testing-library/jest-dom'
import { cleanup, configure } from '@testing-library/react'
import { afterEach, vi } from 'vitest'

// VITE_API_URL is required by src/api/client.ts at module load. Stub a value
// for tests so the fail-fast guard does not abort suite initialization.
vi.stubEnv('VITE_API_URL', 'http://localhost:8000')

// Text kept only for the browser's find is not rendered content.
// In CI, ui:test runs at the same time as root:coverage. A render can
// then take more than the 1 s default of waitFor and findBy (#869).
configure({
  asyncUtilTimeout: 5000,
  defaultIgnore: 'script, style, [hidden="until-found"]',
})

afterEach(() => {
  cleanup()
  // View state is in the URL: do not carry it into the next test.
  window.history.replaceState(null, '', '/')
})

// Mock localStorage for Zustand persist middleware
const localStorageMock = {
  clear: vi.fn(() => undefined),
  getItem: vi.fn(() => null),
  key: vi.fn(() => null),
  length: 0,
  removeItem: vi.fn(() => undefined),
  setItem: vi.fn(() => undefined),
}

Object.defineProperty(globalThis, 'localStorage', {
  value: localStorageMock,
  writable: true,
})

class MutationObserverMock implements MutationObserver {
  disconnect = vi.fn()
  observe = vi.fn()
  takeRecords = vi.fn(() => [] as MutationRecord[])
}

class ResizeObserverMock implements ResizeObserver {
  disconnect = vi.fn()
  observe = vi.fn()
  unobserve = vi.fn()
}

globalThis.ResizeObserver = ResizeObserverMock
globalThis.MutationObserver = MutationObserverMock

// Mock scrollIntoView for Radix Select
Element.prototype.scrollIntoView = vi.fn()

Object.defineProperty(window, 'matchMedia', {
  value: vi.fn().mockImplementation((query) => ({
    addEventListener: vi.fn(),
    addListener: vi.fn(),
    dispatchEvent: vi.fn(),
    matches: false,
    media: query,
    onchange: null,
    removeEventListener: vi.fn(),
    removeListener: vi.fn(),
  })),
  writable: true,
})
