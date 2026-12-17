import { session } from '@/lib/storage'
import { markApiDown, trackApiResponse } from '@/stores/apiStatusStore'
import { useAuthStore } from '@/stores/authStore'
import type { TokenResponse } from '@/types'

function resolveInjectedApiUrl(): string {
  // index.html injects `{{env "IMBI_API_URL"}}`; when served without a
  // templater (e.g. Vite dev) the placeholder reaches the browser literally,
  // so detect the unsubstituted form and fall back.
  const runtime = window.__IMBI_API_URL__
  if (runtime && !runtime.includes('{{')) {
    return runtime
  }
  return import.meta.env.VITE_API_URL
}

// The configured API URL as injected (absolute in deployment), with any
// trailing slash trimmed so the callback URLs built from it concatenate
// cleanly (e.g. `${API_URL}/auth/oauth/.../callback`). A slash-terminated
// IMBI_API_URL would otherwise yield a `//` that breaks exact OAuth redirect
// URI matching. Used to build the IdP callback URLs an admin registers with a
// provider.
export const API_URL = resolveInjectedApiUrl()?.replace(/\/+$/, '')
if (!API_URL) {
  throw new Error('IMBI_API_URL (or VITE_API_URL) is required')
}

// Base path for same-origin API requests. The SPA may be served from more
// than one host (e.g. an internal host plus a public host that fronts the
// MCP OAuth login), so requests must target the document's own origin
// rather than the injected host — otherwise a page served from the public
// host would call the unreachable internal API URL. We keep only the path
// of the injected (production) URL; the Vite-dev fallback is used verbatim
// so a cross-origin dev server still works.
function resolveApiBasePath(): string {
  const runtime = window.__IMBI_API_URL__
  if (runtime && !runtime.includes('{{')) {
    try {
      return new URL(runtime, window.location.origin).pathname.replace(
        /\/+$/,
        '',
      )
    } catch {
      return runtime
    }
  }
  return import.meta.env.VITE_API_URL
}

export const API_BASE_URL = resolveApiBasePath()

export const apiUrl = (path: string): string =>
  path.startsWith('/') ? `${API_BASE_URL}${path}` : `${API_BASE_URL}/${path}`

export class ApiError<T = unknown> extends Error {
  readonly data: T | undefined
  /** The response headers, such as `Retry-After` on a 429. */
  readonly headers: Headers | undefined
  readonly response: { data: T | undefined; status: number; statusText: string }
  readonly status: number
  readonly statusText: string

  constructor(status: number, statusText: string, data?: T, headers?: Headers) {
    super(`HTTP ${status}: ${statusText}`)
    this.name = 'ApiError'
    this.status = status
    this.statusText = statusText
    this.data = data
    this.headers = headers
    // Provide a response shape compatible with existing AxiosError usage
    this.response = { data, status, statusText }
  }
}

/**
 * A token refresh failed because imbi-api did not answer: a network error or
 * a gateway status. The session can still be valid, so the tokens stay and
 * the API-unavailable screen shows instead of the login page.
 */
export class ApiUnavailableError extends Error {
  constructor() {
    super('API unavailable')
    this.name = 'ApiUnavailableError'
  }
}

/**
 * Whether a failed token refresh failed only because imbi-api is down. Every
 * refresh caller uses this rule: an outage keeps the session, any other
 * failure logs out.
 */
export function isApiOutage(error: unknown): boolean {
  return error instanceof ApiUnavailableError
}

let refreshPromise: null | Promise<string> = null

// All tabs send the same refresh cookie. The API rotates it on each use and
// treats a second use as token theft, which revokes the whole family. So
// concurrent refreshes share one promise in this tab, and tabs take turns
// through a Web Lock.
export async function refreshAccessToken(): Promise<string> {
  if (refreshPromise) {
    return refreshPromise
  }

  refreshPromise = (async () => {
    try {
      const staleToken = useAuthStore.getState().accessToken
      if (!('locks' in navigator)) return await requestRefresh()
      return await navigator.locks.request('imbi-refresh', () =>
        refreshUnlessDone(staleToken),
      )
    } finally {
      refreshPromise = null
    }
  })()

  return refreshPromise
}

// Another tab can refresh while this tab waits for the lock. It persists the
// new token to localStorage, so read that before using the cookie again.
async function refreshUnlessDone(staleToken: null | string): Promise<string> {
  await useAuthStore.persist.rehydrate()
  const { accessToken, isTokenExpired } = useAuthStore.getState()
  if (accessToken && accessToken !== staleToken && !isTokenExpired()) {
    return accessToken
  }
  return requestRefresh()
}

async function requestRefresh(): Promise<string> {
  try {
    // The refresh token rides along as an HttpOnly cookie (C2), sent
    // automatically via credentials:'include'; no request body needed.
    const response = await fetch(`${API_BASE_URL}/auth/token/refresh`, {
      credentials: 'include',
      method: 'POST',
    }).catch(() => {
      markApiDown()
      throw new ApiUnavailableError()
    })

    if (trackApiResponse(response)) throw new ApiUnavailableError()
    if (!response.ok) {
      throw new ApiError(response.status, response.statusText)
    }

    // The body can fail on the network after the headers arrive. That is
    // an outage too; only malformed JSON (SyntaxError) ends the session.
    const { access_token } = (await response.json().catch((error: unknown) => {
      if (error instanceof SyntaxError) throw error
      markApiDown()
      throw new ApiUnavailableError()
    })) as TokenResponse
    useAuthStore.getState().setTokens(access_token)

    return access_token
  } catch (error) {
    console.error('[API] Token refresh failed:', error)
    if (!isApiOutage(error)) {
      useAuthStore.getState().clearTokens()
    }
    throw error
  }
}

const SKIP_AUTH_PATHS = [
  '/auth/login',
  '/auth/password-reset/confirm',
  '/auth/providers',
  '/auth/token/refresh',
  '/status',
]

export class ApiClient {
  // Only imbi-api failures drive the API-unavailable screen.
  private readonly tracksApi: boolean

  // Another service on this origin, e.g. imbi-scheduler, passes its own base.
  constructor(private readonly baseUrl: string = API_BASE_URL) {
    this.tracksApi = baseUrl === API_BASE_URL
  }

  async delete<T>(
    url: string,
    signal?: AbortSignal,
    data?: unknown,
  ): Promise<T> {
    return this.request<T>('DELETE', url, { body: data, signal })
  }

  async get<T>(
    url: string,
    params?: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<T> {
    return this.request<T>('GET', url, { params, signal })
  }

  /** GET a file, for example an export, as a Blob. */
  async getBlob(url: string, signal?: AbortSignal): Promise<Blob> {
    const response = await withAuthRetry(
      url,
      (token) =>
        fetch(buildUrl(this.baseUrl, url), {
          credentials: 'include',
          headers: token ? { Authorization: `Bearer ${token}` } : {},
          signal,
        }),
      signal,
      this.tracksApi,
    )
    await throwIfError(response)
    return response.blob()
  }

  async getWithHeaders<T>(
    url: string,
    params?: Record<string, unknown>,
    signal?: AbortSignal,
  ): Promise<{ data: T; headers: Headers }> {
    const fullUrl = buildUrl(this.baseUrl, url, params)

    const response = await withAuthRetry(
      url,
      (token) => {
        const headers: Record<string, string> = {
          'Content-Type': 'application/json',
        }
        if (token) {
          headers['Authorization'] = `Bearer ${token}`
        }

        return fetch(fullUrl, {
          credentials: 'include',
          headers,
          method: 'GET',
          signal,
        })
      },
      signal,
      this.tracksApi,
    )

    if (!response.ok) {
      let errorData: unknown
      try {
        errorData = await response.json()
      } catch {
        /* no body */
      }
      throw new ApiError(
        response.status,
        response.statusText,
        errorData,
        response.headers,
      )
    }

    const data = (await response.json()) as T
    return { data, headers: response.headers }
  }

  async patch<T>(
    url: string,
    data?: unknown,
    signal?: AbortSignal,
  ): Promise<T> {
    return this.request<T>('PATCH', url, { body: data, signal })
  }

  async post<T>(
    url: string,
    data?: unknown,
    signal?: AbortSignal,
    params?: Record<string, unknown>,
  ): Promise<T> {
    return this.request<T>('POST', url, { body: data, params, signal })
  }

  async postFormData<T>(
    url: string,
    formData: FormData,
    signal?: AbortSignal,
  ): Promise<T> {
    const response = await withAuthRetry(
      url,
      (token) => {
        const headers: Record<string, string> = {}
        if (token) {
          headers['Authorization'] = `Bearer ${token}`
        }

        // Don't set Content-Type — browser sets it with boundary for FormData
        return fetch(`${this.baseUrl}${url}`, {
          body: formData,
          credentials: 'include',
          headers,
          method: 'POST',
          signal,
        })
      },
      signal,
      this.tracksApi,
    )

    return parseResponse<T>(response)
  }

  async put<T>(url: string, data?: unknown, signal?: AbortSignal): Promise<T> {
    return this.request<T>('PUT', url, { body: data, signal })
  }

  private async request<T>(
    method: string,
    url: string,
    options: {
      body?: unknown
      headers?: Record<string, string>
      params?: Record<string, unknown>
      signal?: AbortSignal
    } = {},
  ): Promise<T> {
    const { body, headers: extraHeaders, params, signal } = options
    const fullUrl = buildUrl(this.baseUrl, url, params)

    const response = await withAuthRetry(
      url,
      (token) => {
        const headers: Record<string, string> = {
          'Content-Type': 'application/json',
          ...extraHeaders,
        }
        if (token) {
          headers['Authorization'] = `Bearer ${token}`
        }

        const init: RequestInit = {
          credentials: 'include',
          headers,
          method,
          signal,
        }

        if (body !== undefined) {
          init.body = JSON.stringify(body)
        }

        return fetch(fullUrl, init)
      },
      signal,
      this.tracksApi,
    )

    return parseResponse<T>(response)
  }
}

/**
 * Runs `fetcher` with an auth token resolved for `url`, and on a 401 response
 * performs one reactive refresh + retry. Handles the proactive-refresh check,
 * the `refreshPromise` lock (via `refreshAccessToken`), and the terminal
 * behavior when the refresh endpoint itself fails (clear tokens + redirect to
 * login, unless imbi-api is down). URLs matching SKIP_AUTH_PATHS are passed a `null` token
 * and never retried. Set `tracksApi` for imbi-api requests so a network
 * failure or gateway status shows the API-unavailable screen.
 */
export async function withAuthRetry(
  url: string,
  fetcher: (token: null | string) => Promise<Response>,
  signal?: AbortSignal,
  tracksApi = false,
): Promise<Response> {
  const send = tracksApi
    ? (t: null | string) => trackedFetch(fetcher, t)
    : fetcher
  const token = await resolveAuthToken(url)
  const response = await send(token)

  if (response.status !== 401) return response
  if (shouldSkipAuth(url)) return response
  if (signal?.aborted) return response

  try {
    const newToken = await refreshAccessToken()
    return await send(newToken)
  } catch (refreshError) {
    if (isApiOutage(refreshError)) throw refreshError
    console.error(
      '[API] Token refresh failed, redirecting to login',
      refreshError,
    )
    // refreshAccessToken clears tokens in its catch block before rethrowing.
    redirectToLogin()
    return response
  }
}

function buildUrl(
  baseUrl: string,
  url: string,
  params?: Record<string, unknown>,
): string {
  let fullUrl = `${baseUrl}${url}`
  if (params) {
    const searchParams = new URLSearchParams()
    for (const [key, value] of Object.entries(params)) {
      if (value === undefined || value === null) continue
      // Arrays serialize as repeated query params (?k=a&k=b) so they
      // map cleanly to FastAPI ``list[str]`` query params.  String(arr)
      // would join with commas and produce a single key=a,b entry that
      // every list-based endpoint mis-parses as one element.
      if (Array.isArray(value)) {
        for (const item of value) {
          if (item !== undefined && item !== null) {
            searchParams.append(key, String(item))
          }
        }
      } else {
        searchParams.set(key, String(value))
      }
    }
    const qs = searchParams.toString()
    if (qs) fullUrl += `?${qs}`
  }
  return fullUrl
}

async function parseResponse<T>(response: Response): Promise<T> {
  await throwIfError(response)
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

function redirectToLogin(): void {
  const currentPath = window.location.pathname + window.location.search
  if (currentPath !== '/login') {
    session.setItem('imbi_redirect_after_login', currentPath)
    window.location.href = '/login'
  }
}

async function resolveAuthToken(url: string): Promise<null | string> {
  if (shouldSkipAuth(url)) return null
  const authStore = useAuthStore.getState()
  if (authStore.isTokenExpired()) {
    try {
      return await refreshAccessToken()
    } catch (error) {
      if (isApiOutage(error)) throw error
      // Proactive refresh failed; tokens already cleared by
      // refreshAccessToken. Redirect to login and surface the failure
      // rather than sending an unauthenticated request and triggering a
      // second refresh via the 401 handler.
      redirectToLogin()
      throw error instanceof ApiError
        ? error
        : new ApiError(401, 'Token refresh failed')
    }
  }
  return authStore.accessToken
}

function shouldSkipAuth(url: string): boolean {
  // Match the exact request path, not a substring: a substring check would
  // strip auth from any endpoint whose path merely contains a public one,
  // e.g. `/admin/dashboard/status` colliding with `/status`.
  const path = url.split(/[?#]/)[0]
  return SKIP_AUTH_PATHS.includes(path)
}

/** Throw an ApiError, with the JSON body as its data, if not ok. */
async function throwIfError(response: Response): Promise<void> {
  if (response.ok) return
  let errorData: unknown
  try {
    errorData = await response.json()
  } catch {
    /* no body */
  }
  throw new ApiError(
    response.status,
    response.statusText,
    errorData,
    response.headers,
  )
}

// Feeds the API-unavailable screen: a network failure or a gateway status
// means imbi-api is down. An aborted request says nothing about the API.
async function trackedFetch(
  fetcher: (token: null | string) => Promise<Response>,
  token: null | string,
): Promise<Response> {
  try {
    const response = await fetcher(token)
    trackApiResponse(response)
    return response
  } catch (error) {
    if (!(error instanceof DOMException && error.name === 'AbortError')) {
      markApiDown()
    }
    throw error
  }
}

export const apiClient = new ApiClient()
