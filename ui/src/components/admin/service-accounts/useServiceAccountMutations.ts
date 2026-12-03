import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  createClientCredential,
  createServiceAccountApiKey,
  revokeClientCredential,
  revokeServiceAccountApiKey,
  rotateClientCredential,
  rotateServiceAccountApiKey,
  updateServiceAccount,
  updateServiceAccountRole,
} from '@/api/endpoints'
import { extractApiErrorDetail } from '@/lib/apiError'
import { buildReplacePatch } from '@/lib/json-patch'
import type { ClientCredentialCreate, ServiceAccount } from '@/types'

export function useServiceAccountMutations(
  orgSlug: string,
  account: ServiceAccount,
) {
  const queryClient = useQueryClient()

  const updateRoleMutation = useMutation({
    mutationFn: (roleSlug: string) =>
      updateServiceAccountRole(
        orgSlug,
        account.slug,
        buildReplacePatch({ role_slug: roleSlug }),
      ),
    onError: (error: unknown) => {
      toast.error(`Failed to update role: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['serviceAccount', orgSlug, account.slug],
      })
    },
  })

  const createApiKeyMutation = useMutation({
    mutationFn: (name: string) =>
      createServiceAccountApiKey(orgSlug, account.slug, { name }),
    onError: (error: unknown) => {
      toast.error(`Failed to create API key: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['serviceAccountApiKeys', orgSlug, account.slug],
      })
    },
  })

  const revokeApiKeyMutation = useMutation({
    mutationFn: (keyId: string) =>
      revokeServiceAccountApiKey(orgSlug, account.slug, keyId),
    onError: (error: unknown) => {
      toast.error(`Failed to revoke API key: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['serviceAccountApiKeys', orgSlug, account.slug],
      })
    },
  })

  const rotateApiKeyMutation = useMutation({
    mutationFn: (keyId: string) =>
      rotateServiceAccountApiKey(orgSlug, account.slug, keyId),
    onError: (error: unknown) => {
      toast.error(`Failed to rotate API key: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['serviceAccountApiKeys', orgSlug, account.slug],
      })
    },
  })

  const createCredentialMutation = useMutation({
    mutationFn: (data: ClientCredentialCreate) =>
      createClientCredential(orgSlug, account.slug, data),
    onError: (error: unknown) => {
      toast.error(
        `Failed to create credential: ${extractApiErrorDetail(error)}`,
      )
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['clientCredentials', orgSlug, account.slug],
      })
    },
  })

  const revokeCredentialMutation = useMutation({
    mutationFn: (clientId: string) =>
      revokeClientCredential(orgSlug, account.slug, clientId),
    onError: (error: unknown) => {
      toast.error(
        `Failed to revoke credential: ${extractApiErrorDetail(error)}`,
      )
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['clientCredentials', orgSlug, account.slug],
      })
    },
  })

  const rotateCredentialMutation = useMutation({
    mutationFn: (clientId: string) =>
      rotateClientCredential(orgSlug, account.slug, clientId),
    onError: (error: unknown) => {
      toast.error(
        `Failed to rotate credential: ${extractApiErrorDetail(error)}`,
      )
    },
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ['clientCredentials', orgSlug, account.slug],
      })
    },
  })

  const setAvatarMutation = useMutation({
    mutationFn: (avatarUrl: string) =>
      updateServiceAccount(
        orgSlug,
        account.slug,
        buildReplacePatch({ avatar_url: avatarUrl }),
      ),
    onError: (error: unknown) => {
      toast.error(`Failed to save avatar: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['serviceAccounts', orgSlug] })
      queryClient.invalidateQueries({
        queryKey: ['serviceAccount', orgSlug, account.slug],
      })
    },
  })

  const removeAvatarMutation = useMutation({
    mutationFn: () =>
      updateServiceAccount(
        orgSlug,
        account.slug,
        buildReplacePatch({ avatar_url: null }),
      ),
    onError: (error: unknown) => {
      toast.error(`Failed to remove avatar: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['serviceAccounts', orgSlug] })
      queryClient.invalidateQueries({
        queryKey: ['serviceAccount', orgSlug, account.slug],
      })
    },
  })

  return {
    createApiKeyMutation,
    createCredentialMutation,
    removeAvatarMutation,
    revokeApiKeyMutation,
    revokeCredentialMutation,
    rotateApiKeyMutation,
    rotateCredentialMutation,
    setAvatarMutation,
    updateRoleMutation,
  }
}
