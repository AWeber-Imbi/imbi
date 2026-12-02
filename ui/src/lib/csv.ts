/**
 * Client-side CSV export.
 *
 * Every report builds its rows in the browser already, so the export is
 * a pure client concern — no round trip, and what downloads is exactly
 * what the filters left on screen.
 */

/** Save `blob` as a file with the browser's download. */
export function downloadBlob(filename: string, blob: Blob): void {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.download = filename
  a.href = url
  a.style.display = 'none'
  document.body.append(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

/**
 * Build a CSV from `header` + `rows` and hand it to the browser as a
 * download named `filename`.
 *
 * The anchor is attached to the document before it is clicked and the
 * object URL is revoked on a later tick: Firefox ignores a synthetic
 * click on a detached anchor, and revoking in the same tick can abort
 * a download the browser has only just started.
 *
 * The blob leads with a BOM and declares its charset because Excel on
 * Windows otherwise decodes the file with the local ANSI code page,
 * corrupting the non-ASCII project, team, and package names the
 * reports export.
 */
export function downloadCsv(
  filename: string,
  header: string[],
  rows: unknown[][],
): void {
  downloadBlob(
    filename,
    new Blob(['\uFEFF', toCsv(header, rows)], {
      type: 'text/csv;charset=utf-8',
    }),
  )
}

/** Render a header row plus data rows as CSV text. */
export function toCsv(header: string[], rows: unknown[][]): string {
  return [
    header.map(quote).join(','),
    ...rows.map((row) => row.map(quote).join(',')),
  ].join('\n')
}

/**
 * Quote one field, doubling any embedded quotes per RFC 4180.
 *
 * A field that opens with `=`, `+`, `-`, or `@` is prefixed with an
 * apostrophe first. RFC quoting does not stop a spreadsheet from
 * evaluating such a value as a formula, and these exports carry
 * user-supplied project, team, and package names.
 */
function quote(value: unknown): string {
  const text = String(value ?? '')
  const safe = FORMULA_LEAD.test(text) ? `'${text}` : text
  return `"${safe.replace(/"/g, '""')}"`
}

/** A field a spreadsheet would evaluate rather than display. */
const FORMULA_LEAD = /^[\t\r\n ]*[=+\-@]/
