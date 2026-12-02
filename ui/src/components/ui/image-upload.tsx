import { type ChangeEvent, useRef } from 'react'

import { Slot } from '@radix-ui/react-slot'
import { useMutation } from '@tanstack/react-query'
import { Loader2, Upload } from 'lucide-react'

import { uploadFile } from '@/api/endpoints'
import { Button, type ButtonProps } from '@/components/ui/button'
import { useOptionalOrganization } from '@/contexts/OrganizationContext'

const TYPES = ['image/png', 'image/jpeg', 'image/svg+xml']

export interface ImageUploadProps extends Omit<ButtonProps, 'onError'> {
  maxSizeKB?: number
  onError?: (message: string) => void
  onPendingChange?: (pending: boolean) => void
  onUpload: (orgSlug: string, id: string) => void
}

/**
 * Opens the file dialog, checks the image and uploads it. Renders an
 * "Upload image" button, or makes its only child the trigger with
 * `asChild`.
 */
export function ImageUpload({
  asChild = false,
  children,
  disabled,
  maxSizeKB = 500,
  onError,
  onPendingChange,
  onUpload,
  ...props
}: ImageUploadProps) {
  const input = useRef<HTMLInputElement>(null)
  // An upload belongs to the selected organization.
  const orgSlug = useOptionalOrganization()?.selectedOrganization?.slug
  const upload = useMutation({
    mutationFn: ({ file, slug }: { file: File; slug: string }) =>
      uploadFile(slug, file),
    onMutate: () => onPendingChange?.(true),
    onSettled: () => onPendingChange?.(false),
  })

  const onFile = async (e: ChangeEvent<HTMLInputElement>) => {
    const picked = e.target.files?.[0]
    e.target.value = ''
    if (!picked) return
    onError?.('')
    if (!TYPES.includes(picked.type)) {
      onError?.('Upload a PNG, JPG or SVG image.')
      return
    }
    const sizeKB = picked.size / 1024
    if (sizeKB > maxSizeKB) {
      onError?.(
        `The image is ${Math.round(sizeKB)} KB. Upload one under ${maxSizeKB} KB.`,
      )
      return
    }
    // One slug for the upload and the value: the selection can change
    // while the upload runs.
    const slug = orgSlug!
    try {
      onUpload(slug, (await upload.mutateAsync({ file: picked, slug })).id)
    } catch {
      onError?.('The upload failed. Try again.')
    }
  }

  const trigger = {
    disabled: disabled || !orgSlug || upload.isPending,
    onClick: () => input.current?.click(),
    title: `PNG, JPG or SVG, up to ${maxSizeKB} KB`,
    type: 'button' as const,
  }

  return (
    <>
      <input
        accept=".png,.jpg,.jpeg,.svg"
        aria-label="Image file"
        className="hidden"
        onChange={(e) => void onFile(e)}
        ref={input}
        type="file"
      />
      {asChild ? (
        <Slot {...props} {...trigger}>
          {children}
        </Slot>
      ) : (
        <Button {...props} {...trigger}>
          {upload.isPending ? (
            <Loader2 className="animate-spin" data-icon="inline-start" />
          ) : (
            <Upload data-icon="inline-start" />
          )}
          {children ?? (upload.isPending ? 'Uploading' : 'Upload image')}
        </Button>
      )}
    </>
  )
}
