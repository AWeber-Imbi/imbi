import * as Sentry from '@sentry/react'

// The query string and fragment of each URL in a text (any word that has a
// slash before them), or of a text that is only a query string or a fragment.
const URL_SUFFIX = /(^|\/[^\s/?#]*)[?#]\S*/g

export function initSentry(): void {
  const dsn = resolveDsn()
  if (!dsn) return

  Sentry.init({
    beforeSend: stripUrls,
    beforeSendTransaction: stripUrls,
    dsn,
    integrations: [Sentry.browserTracingIntegration()],
    sendDefaultPii: false,
    tracesSampleRate: 0.1,
  })
}

// The OAuth callback arrives as /dashboard#access_token=..., and the SDK puts
// the page URL in events, breadcrumbs and spans: drop the query string and
// the fragment everywhere.
export function stripUrls<T extends object>(event: T): T {
  for (const [key, value] of Object.entries(event)) {
    // Internal to the SDK, never sent, and circular.
    if (key === 'sdkProcessingMetadata') continue
    if (typeof value === 'string') {
      ;(event as Record<string, unknown>)[key] = value.replace(URL_SUFFIX, '$1')
    } else if (value && typeof value === 'object') {
      stripUrls(value)
    }
  }
  return event
}

function resolveDsn(): string | undefined {
  const runtime = window.__IMBI_SENTRY_DSN__
  if (runtime && !runtime.includes('{{')) {
    return runtime
  }
  return import.meta.env.VITE_SENTRY_DSN
}
