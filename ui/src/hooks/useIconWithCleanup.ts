import { useCallback } from 'react'

import { useMutation } from '@tanstack/react-query'

import { deleteUpload } from '@/api/endpoints'

/**
 * Returns a setter that cleans up any previously uploaded file before
 * applying the new icon value. Pass the current icon value and the
 * real setter. Hand the returned function to IconPicker's `onChange`.
 */
export function useIconWithCleanup(
  currentIcon: string,
  setIcon: (v: string) => void,
) {
  const { mutate: mutateDeleteUpload } = useMutation({
    mutationFn: deleteUpload,
  })

  return useCallback(
    (newValue: string) => {
      // If the current icon is an uploaded file and we are replacing it
      // with a different non-empty value (e.g. switching to a Simple Icon),
      // delete the old upload from the server. Skip cleanup when newValue
      // is empty: the form may still be cancelled, which keeps the upload.
      if (currentIcon && newValue !== currentIcon && newValue !== '') {
        const match = currentIcon.match(
          /^\/organizations\/([^/]+)\/uploads\/([^/]+)$/,
        )
        if (match) {
          const [, orgSlug, id] = match.map(decodeURIComponent)
          mutateDeleteUpload(
            { id, orgSlug },
            {
              onError: () => {
                // Best-effort cleanup; ignore errors
              },
            },
          )
        }
      }
      setIcon(newValue)
    },
    [currentIcon, setIcon, mutateDeleteUpload],
  )
}
