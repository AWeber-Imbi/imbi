/** Starred rows first; keeps the order of the rest (sort is stable). */
export const starredFirst = <T extends { starred: boolean }>(rows: T[]) =>
  [...rows].sort((a, b) => Number(b.starred) - Number(a.starred))
