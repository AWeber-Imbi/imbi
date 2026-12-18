/** What the text of the add field names. */
export type LinkTarget =
  | { kind: 'project'; q: string }
  | { kind: 'ticket'; shortId: string }
  | { kind: 'url'; link: 'pull_request' | 'reference'; url: string }

/** What a reference URL points to, as its row says it. */
export type ReferenceKind = 'advisory' | 'other' | 'repository'

const ADVISORY = /\/advisories\/|\b(CVE-\d{4}-\d+|GHSA-\w{4})/i

/** Pull request pages: `owner/name/pull/1` (GitHub), `pull-requests`
 * (Bitbucket), and `group/…/name/-/merge_requests/1` (GitLab). */
const PULL_REQUEST =
  /^\/(?:([^/]+\/[^/]+)\/pull(?:-requests)?|((?:(?!\/-\/).)+)\/-\/merge_requests)\/\d+(?:\/|$)/

/** The short id of a ticket: its prefix (ADR 0041) and its number. */
export const SHORT_ID = /^[A-Z][A-Z0-9]*-\d+$/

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
  // A project slug can end in a number too, but it has no upper case.
  if (SHORT_ID.test(value) || /^t-\d+$/.test(value))
    return { kind: 'ticket', shortId: value.toUpperCase() }
  return { kind: 'project', q: value.toLowerCase() }
}

/** The `owner/name` of a pull request URL, or its host. */
export function pullRequestRepo(link: string): string {
  const match = PULL_REQUEST.exec(parseUrl(link)?.pathname ?? '')
  return match?.[1] ?? match?.[2] ?? linkHost(link)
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
