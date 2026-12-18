import { useCallback } from 'react'

import { useUrlPatch } from '@/hooks/useUrlPatch'
import { useUrlSearchQuery } from '@/hooks/useUrlSearchQuery'

/** A switch, in a search param: `1` is on, no param is off. */
export function useUrlFlag(name: string): [boolean, (on: boolean) => void] {
  const [params, patch] = useUrlPatch()
  const set = useCallback(
    (on: boolean) => patch({ [name]: on ? '1' : null }),
    [name, patch],
  )
  return [params.get(name) === '1', set]
}

/**
 * One view option (a tab, a filter, a time range) in a search param, so
 * a link opens the page with it. The URL leaves out `fallback`. A value
 * that is not in `allowed` reads as `fallback`.
 */
export function useUrlParam(
  name: string,
  fallback: string,
): [string, (value: string) => void]
export function useUrlParam<T extends string>(
  name: string,
  fallback: T,
  allowed: readonly T[],
): [T, (value: T) => void]
export function useUrlParam<T extends string>(
  name: string,
  fallback: T,
  allowed?: readonly T[],
): [T, (value: T) => void] {
  const [params, patch] = useUrlPatch()
  const raw = params.get(name) as null | T
  const value =
    raw === null || (allowed && !allowed.includes(raw)) ? fallback : raw
  const set = useCallback(
    (next: T) => patch({ [name]: next === fallback ? null : next }),
    [fallback, name, patch],
  )
  return [value, set]
}

/** The text of a search box, kept in a search param. */
export function useUrlSearch(name = 'q'): [string, (value: string) => void] {
  const { inputQuery, setInputQuery } = useUrlSearchQuery(name)
  return [inputQuery, setInputQuery]
}
