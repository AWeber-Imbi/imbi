/** The first 7 characters of a commit SHA, or a dash. */
export const shortSha = (sha?: null | string) => sha?.slice(0, 7) ?? '—'
