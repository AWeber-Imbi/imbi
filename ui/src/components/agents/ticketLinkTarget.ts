/** What the text of the add field names. */
export type LinkTarget =
  | { kind: 'project'; q: string }
  | { kind: 'ticket'; shortId: string }
  | { kind: 'url'; link: 'pull_request' | 'reference'; url: string }

/** What a reference URL points to, as its row says it. */
export type ReferenceKind = 'advisory' | 'other' | 'repository'

const ADVISORY = /\/advisories\/|\b(CVE-\d{4}-\d+|GHSA-\w{4})/i

/** GitHub, GitLab, and Bitbucket pull request pages. */
const PULL_REQUEST =
  /^\/(.+?)\/(?:pull|pull-requests|-\/merge_requests)\/\d+(?:\/|$)/

const CODE_HOST = /(^|\.)(github|gitlab|bitbucket)\./i

/** The host of `link`, or `link` when it is not a URL. */
export function linkHost(link: string): string {
  return parseUrl(link)?.host ?? link
}

/** The target of `text`; null when it is empty or a broken URL. */
export function linkTarget(text: string): LinkTarget | null {
  const value = text.trim()
  if (!value) return null
  if (/^https?:/i.test(value)) {
    const url = /\s/.test(value) ? null : parseUrl(value)
    if (!url) return null
    return {
      kind: 'url',
      link: PULL_REQUEST.test(url.pathname) ? 'pull_request' : 'reference',
      url: value,
    }
  }
  if (/^t-\d+$/i.test(value))
    return { kind: 'ticket', shortId: value.toUpperCase() }
  return { kind: 'project', q: value.toLowerCase() }
}

/** The `owner/name` of a pull request URL, or its host. */
export function pullRequestRepo(link: string): string {
  const url = parseUrl(link)
  return (url && PULL_REQUEST.exec(url.pathname)?.[1]) ?? linkHost(link)
}

export function referenceKind(link: string): ReferenceKind {
  if (ADVISORY.test(link)) return 'advisory'
  const url = parseUrl(link)
  return url &&
    CODE_HOST.test(url.host) &&
    /^\/[^/]+\/[^/]+\/?$/.test(url.pathname)
    ? 'repository'
    : 'other'
}

function parseUrl(link: string): null | URL {
  try {
    return new URL(link)
  } catch {
    return null
  }
}
