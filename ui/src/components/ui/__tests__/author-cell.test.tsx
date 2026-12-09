import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'

import { AuthorCell, githubAuthor, imbiAuthor } from '../author-cell'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const names = new Map([['jane@example.com', 'Jane Doe']])
const logins = new Map([['jdoe', 'jane@example.com']])

describe('author cell', () => {
  it('maps a known GitHub login to the Imbi user and their profile', () => {
    const info = githubAuthor('jdoe', logins, names)
    expect(info.tooltip).toBe('Jane Doe')
    render(<AuthorCell info={info} />)
    expect(screen.getByRole('link', { name: 'Jane Doe' })).toHaveAttribute(
      'href',
      '/users/jane%40example.com',
    )
  })

  it('falls back to the GitHub login, with no profile link', () => {
    const info = githubAuthor('octocat', logins, names)
    expect(info.tooltip).toBe('octocat')
    render(<AuthorCell info={info} />)
    expect(screen.queryByRole('link')).not.toBeInTheDocument()
  })

  it('names an Imbi principal from the display names, else the given name', () => {
    expect(imbiAuthor('jane@example.com', names, 'x').tooltip).toBe('Jane Doe')
    expect(imbiAuthor('sa-bot', names, 'Mender').tooltip).toBe('Mender')
  })
})
