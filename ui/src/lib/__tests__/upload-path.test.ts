import { describe, expect, it } from 'vitest'

import { isUploadPath, parseUploadPath } from '@/lib/icons'

describe('parseUploadPath', () => {
  it('reads the organization and id', () => {
    expect(parseUploadPath('/organizations/acme/uploads/u1')).toEqual({
      id: 'u1',
      orgSlug: 'acme',
    })
  })

  it('returns null for a malformed percent escape', () => {
    expect(parseUploadPath('/organizations/acme/uploads/%')).toBeNull()
    expect(isUploadPath('/organizations/acme/uploads/%')).toBe(false)
  })
})
