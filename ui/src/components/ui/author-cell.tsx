/* eslint-disable react-refresh/only-export-components */
import type { ReactNode } from 'react'

import { UserIdentity } from './user-identity'

/** Who to show in an author cell, and the name for its tooltip. */
export interface AuthorInfo {
  actor: string | undefined
  displayNamesForUser: Map<string, string> | undefined
  emailOrAuthor: string
  linkToProfile: boolean
  tooltip: string
}

/**
 * The author (or reviewer) cell of a table: a small avatar with the
 * name in its tooltip, linked to the profile when there is an email.
 * ``children`` overlays a badge; ``label`` replaces the tooltip text.
 */
export function AuthorCell({
  children,
  info,
  label,
}: {
  children?: ReactNode
  info: AuthorInfo
  label?: string
}) {
  return (
    <span aria-label={label} className="relative inline-flex">
      <UserIdentity
        actor={info.actor}
        displayNames={info.displayNamesForUser}
        email={info.actor ? undefined : info.emailOrAuthor}
        hideName
        linkToProfile={info.linkToProfile}
        size="small"
        title={label ?? info.tooltip}
      />
      {children}
    </span>
  )
}

/**
 * A GitHub login as an author: the Imbi user it maps to when known,
 * else the login itself (no profile link).
 */
export function githubAuthor(
  login: string,
  loginToEmail: Map<string, string>,
  displayNames: Map<string, string>,
): AuthorInfo {
  const email = loginToEmail.get(login)
  return email ? imbiAuthor(email, displayNames, login) : githubActor(login)
}

/** An Imbi principal (a user email or a service account) as an author. */
export function imbiAuthor(
  principal: string,
  displayNames: Map<string, string>,
  name: string,
): AuthorInfo {
  return {
    actor: undefined,
    displayNamesForUser: displayNames,
    emailOrAuthor: principal,
    linkToProfile: true,
    tooltip: displayNames.get(principal) ?? name,
  }
}

function githubActor(login: string): AuthorInfo {
  return {
    actor: login,
    displayNamesForUser: undefined,
    emailOrAuthor: login,
    linkToProfile: false,
    tooltip: login,
  }
}
