import { ApiError } from '@/api/client'

/** The ``error`` code of an ``{error, message}`` API detail, if any. */
export function apiErrorCode(error: unknown): string | undefined {
  if (!(error instanceof ApiError)) return undefined
  const detail = (error.data as undefined | { detail?: unknown })?.detail
  return typeof detail === 'object' && detail !== null
    ? (detail as { error?: string }).error
    : undefined
}

/** The ``detail`` of an API error with the ``error`` code `code`, if any. */
export function apiErrorDetail<T extends object>(
  error: unknown,
  code: string,
): T | undefined {
  return apiErrorCode(error) === code
    ? ((error as ApiError).data as { detail: T }).detail
    : undefined
}

/**
 * Extract a human-readable message from an error produced by ApiClient.
 * Handles ApiError instances, generic Error instances, string errors, and
 * anything else with the provided fallback.
 *
 * FastAPI's HTTPException can carry a non-string ``detail`` (e.g. the
 * ``identity_required`` 401 returns ``{error, plugin_id, start_url}``).
 * Callers expect a string here, so we coerce shaped objects rather than
 * returning them unchanged — otherwise React renders crash with
 * "Objects are not valid as a React child".
 */
export function extractApiErrorDetail(
  error: unknown,
  fallback = 'Unknown error',
): string {
  if (error instanceof ApiError) {
    const data = error.data as
      | undefined
      | {
          detail?:
            | string
            | { [k: string]: unknown; error?: string; message?: string }
            | { msg?: string }[]
          message?: string
        }
    const detail = data?.detail
    if (typeof detail === 'string' && detail) return detail
    // A FastAPI 422 has a list of validation errors.
    if (Array.isArray(detail)) {
      return (
        detail
          .map((d) => d?.msg)
          .filter(Boolean)
          .join('; ') || error.message
      )
    }
    if (detail && typeof detail === 'object') {
      // ``{error, message}`` details (e.g. invalid_configuration): the
      // message explains the problem, the error is only a code.
      if (typeof detail.message === 'string' && detail.message)
        return detail.message
      // ``{error, errors}`` details (e.g. invalid_definition) list why.
      if (
        Array.isArray(detail.errors) &&
        detail.errors.length &&
        detail.errors.every((e) => typeof e === 'string')
      )
        return detail.errors.join('; ')
      if (typeof detail.error === 'string' && detail.error) return detail.error
      try {
        return JSON.stringify(detail)
      } catch {
        return error.message
      }
    }
    return data?.message || error.message
  }
  if (error instanceof Error) return error.message
  if (typeof error === 'string') return error
  return fallback
}
