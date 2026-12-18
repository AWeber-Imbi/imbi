import { useCallback, useLayoutEffect, useRef } from 'react'

import {
  type Location,
  useLocation,
  useNavigate,
  useSearchParams,
} from 'react-router-dom'

/**
 * New values of search params; null, '' and [] remove the param. An array
 * can hold '', for example the filter value of rows with no version.
 */
export type UrlPatch = Record<string, null | readonly string[] | string>

// The params that were written from a location which is still rendered. A
// second patch in the same event starts from these, so it keeps the first.
const written = new WeakMap<Location, URLSearchParams>()

/**
 * The search params, and a function that changes some of them. The function
 * is stable while the path is the same. A patch that changes nothing does
 * not navigate.
 */
export function useUrlPatch(): [URLSearchParams, (patch: UrlPatch) => void] {
  const [params] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  const latest = useRef(location)
  useLayoutEffect(() => {
    latest.current = location
  }, [location])
  const patch = useCallback(
    (changes: UrlPatch) => {
      const from =
        written.get(latest.current) ??
        new URLSearchParams(latest.current.search)
      const next = new URLSearchParams(from)
      for (const [name, value] of Object.entries(changes)) {
        next.delete(name)
        if (typeof value === 'string') {
          if (value) next.set(name, value)
        } else value?.forEach((v) => next.append(name, v))
      }
      if (next.toString() === from.toString()) return
      written.set(latest.current, next)
      // A filter change is not a page: Back leaves the page.
      navigate(
        { hash: latest.current.hash, search: next.toString() },
        { replace: true },
      )
    },
    [navigate],
  )
  return [params, patch]
}
