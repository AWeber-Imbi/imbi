/** Starred rows first; keeps the order of the rest (sort is stable). */
export const starredFirst = <T extends { starred: boolean }>(rows: T[]) =>
  [...rows].sort((a, b) => Number(b.starred) - Number(a.starred))

/** The values of a `starred` table facet. */
export const starredFacet = (row: { starred: boolean }) => [
  row.starred ? 'yes' : 'no',
]

/** The label of a `starred` facet value. */
export const starredLabel = (value: string) =>
  value === 'yes' ? 'Starred' : 'Not starred'
