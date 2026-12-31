import {
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import {
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import {
  Check,
  CopyPlus,
  Eye,
  EyeOff,
  History,
  Lock,
  Plus,
  Search,
  Settings2,
  Trash2,
} from 'lucide-react'
import {
  Group,
  Panel,
  Separator,
  useDefaultLayout,
} from 'react-resizable-panels'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import {
  deleteConfigurationKey,
  fetchConfigurationValues,
  getConfigurationPrefix,
  listConfigurationKeys,
  listProjectPlugins,
  setConfigurationValue,
} from '@/api/endpoints'
import { ConfigHistoryDialog } from '@/components/project/ConfigHistoryDialog'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardTitle } from '@/components/ui/card'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { Input } from '@/components/ui/input'
import { SavedIndicator } from '@/components/ui/saved-indicator'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Sk } from '@/components/ui/skeleton'
import { Textarea } from '@/components/ui/textarea'
import { IconTooltip } from '@/components/ui/tooltip'
import { useTheme } from '@/contexts/ThemeContext'
import { useSavedFlash } from '@/hooks/useSavedFlash'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { apiErrorDetail, extractApiErrorDetail } from '@/lib/apiError'
import { deriveChipColors } from '@/lib/chip-colors'
import { parseServerTs } from '@/lib/formatDate'
import { containsCredentials, maskSecret } from '@/lib/maskSecret'
import { settingsPath } from '@/lib/nav'
import { storage } from '@/lib/storage'
import { cn, sortEnvironments } from '@/lib/utils'
import type { ConfigKeyResponse, Environment } from '@/types'

const DATA_TYPES = ['string', 'string_list', 'secret'] as const
type DataType = (typeof DATA_TYPES)[number]
const DATA_TYPE_LABELS: Record<DataType, string> = {
  secret: 'Secret',
  string: 'String',
  string_list: 'String List',
}

const COMMON_PREFIX_MIN_DEPTH = 3
// ProjectDetail's `py-8` bottom padding, in pixels.
const PAGE_BOTTOM_PADDING = 32

interface AggregatedKey {
  data_type: DataType
  envs: Record<string, PerEnvKey | undefined>
  key: string
  last_modified: null | string
  secret: boolean
}

interface ConfigurationTabProps {
  environments: Environment[]
  orgSlug: string
  projectId: string
}

interface CreateDraft {
  data_type: DataType
  key: string
  targets?: string[]
  values: Record<string, string>
}

interface DetailPaneProps {
  draft?: CreateDraft
  duplicateBlockedReason?: null | string
  environments: Environment[]
  isCreate?: boolean
  onAdd?: () => void
  onCancel?: () => void
  onCommitType?: (type: DataType) => void
  onCommitValue?: (envSlug: string, value: string) => void
  onCreate?: () => void
  onDelete?: () => void
  onDraftChange?: (next: CreateDraft) => void
  onDuplicate?: () => void
  onShowHistory?: (env: Environment) => void
  onToggleReveal?: (envSlug: string, key: string) => void
  prefix: string
  revealed?: Record<string, boolean>
  savedFlash: boolean
  selected?: AggregatedKey
  typeOverride?: DataType | null
  valueLoadingByEnv?: Record<string, boolean>
  valuesByEnv?: Record<string, Record<string, unknown>>
  writeStatus?: (envSlug: string) => { flash: boolean; written: boolean }
}

interface DuplicateGateInput {
  environments: Environment[]
  key: AggregatedKey
  valueErrorByEnv: Record<string, boolean>
  valueLoadingByEnv: Record<string, boolean>
  valuesByEnv: Record<string, Record<string, unknown>>
}

interface EnvRowProps {
  dataType: DataType
  env: Environment
  isCreate: boolean
  isLoadingValue?: boolean
  isSecret: boolean
  isSet: boolean
  onCommit: (value: string) => void
  onShowHistory?: () => void
  onToggleReveal: () => void
  revealed: boolean
  saved?: boolean
  value: string | undefined
}

interface LocalWrite extends WriteValue {
  env: string
  key: string
  // The last saved value, restored if this newer write fails.
  saved?: WriteValue
  source: string | undefined
}

interface ParamListProps {
  filter: string
  items: AggregatedKey[]
  onSelect: (key: string) => void
  prefix: string
  selectedKey: null | string
}

interface PerEnvKey {
  data_type: DataType
  last_modified: null | string
  secret: boolean
}

interface WriteValue {
  id: number
  // Absent while the request is in flight.
  savedAt?: number
  value: string
}

export function ConfigurationTab({
  environments,
  orgSlug,
  projectId,
}: ConfigurationTabProps) {
  const queryClient = useQueryClient()
  const sortedEnvironments = useMemo(
    () => sortEnvironments(environments ?? []),
    [environments],
  )
  const envSlugs = useMemo(
    () => sortedEnvironments.map((e) => e.slug),
    [sortedEnvironments],
  )

  const [source, setSource] = useUrlParam('source', '')
  const [filter, setFilter] = useUrlSearch()
  // The selected key lives in ``?key=`` so a key can be deep-linked.
  const [searchParams, setSearchParams] = useSearchParams()
  const selectedKey = searchParams.get('key')
  const setSelectedKey = (key: null | string) =>
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev)
      if (key) next.set('key', key)
      else next.delete('key')
      return next
    })
  const [mode, setMode] = useState<'create' | 'view'>('view')
  const [revealed, setRevealed] = useState<Record<string, boolean>>({})
  const [confirmDelete, setConfirmDelete] = useState<null | string>(null)
  const [historyFor, setHistoryFor] = useState<null | {
    env: Environment
    key: string
  }>(null)
  const [savedFlash, setSavedFlash] = useState(false)
  // Values this tab wrote, shown until the server data has them.
  const [writes, setWrites] = useState<Record<string, LocalWrite>>({})
  const { flash: flashWrite, saved: flashedWrites } = useSavedFlash(3000)
  // The newest request for each write, so an older one cannot settle it.
  const latestWrite = useRef<Record<string, number>>({})
  const lastWriteId = useRef(0)
  const [typeOverride, setTypeOverride] = useState<null | {
    key: string
    type: DataType
  }>(null)
  const [draft, setDraft] = useState<CreateDraft>({
    data_type: 'string',
    key: '',
    values: {},
  })

  const { defaultLayout, onLayoutChanged } = useDefaultLayout({
    // v2 key — the prior id stored layouts whose sizes were interpreted as
    // pixels by react-resizable-panels v4, locking the list pane to ~28px.
    id: 'imbi:config-tab:split:v2',
    panelIds: ['list', 'detail'],
    storage,
  })

  // Fit the editor to the space below its top edge, so Save stays on
  // screen however tall the project header is. Measure after every
  // render, on window resize, and when the page body changes size (the
  // header can grow, for example an inline description edit, without a
  // render here).
  const groupEl = useRef<HTMLDivElement>(null)
  const [groupHeight, setGroupHeight] = useState<number>()
  const fitGroup = () => {
    const el = groupEl.current
    if (!el) return
    const top = el.getBoundingClientRect().top + window.scrollY
    const next = Math.floor(window.innerHeight - top - PAGE_BOTTOM_PADDING)
    setGroupHeight((prev) => (prev === next ? prev : next))
  }
  useLayoutEffect(fitGroup)
  useEffect(() => {
    const observer = new ResizeObserver(fitGroup)
    observer.observe(document.body)
    window.addEventListener('resize', fitGroup)
    return () => {
      observer.disconnect()
      window.removeEventListener('resize', fitGroup)
    }
    // fitGroup only reads refs and window, so the first one is enough.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const flashTimer = useRef<null | ReturnType<typeof setTimeout>>(null)
  const flashSaved = () => {
    setSavedFlash(true)
    if (flashTimer.current) clearTimeout(flashTimer.current)
    flashTimer.current = setTimeout(() => setSavedFlash(false), 1400)
  }
  // A create can finish after the tab unmounts. Its key selection then
  // must not navigate back to this tab.
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      if (flashTimer.current) clearTimeout(flashTimer.current)
    }
  }, [])

  const { data: assignments } = useQuery({
    queryFn: ({ signal }) => listProjectPlugins(orgSlug, projectId, signal),
    queryKey: ['project-plugins', orgSlug, projectId],
    staleTime: 5 * 60 * 1000,
  })

  const configAssignments =
    assignments?.filter((a) => a.plugin_type === 'configuration') ?? []
  const sources = configAssignments.map((a) => ({
    id: a.plugin_id,
    label: a.label,
  }))
  const activeSource = sources.some((s) => s.id === source)
    ? source
    : sources[0]?.id
  const supportsHistory = Boolean(
    configAssignments.find((a) => a.plugin_id === activeSource)
      ?.supports_history,
  )
  // The plugin's `path_prefix` can only be expanded server-side: keys come
  // back with the prefix stripped, and `${project_type_slug}` is remapped
  // by an integration-level option the client doesn't have. Asking without
  // an environment leaves `${environment}` literal, which is what we want
  // at the panel level — it varies per row.
  const { data: configuredPrefix } = useQuery({
    enabled: Boolean(activeSource),
    queryFn: ({ signal }) =>
      getConfigurationPrefix(
        orgSlug,
        projectId,
        { source: activeSource },
        signal,
      ),
    queryKey: ['config-prefix', orgSlug, projectId, activeSource],
    staleTime: 5 * 60 * 1000,
  })

  // Reset reveals whenever the data scope changes.
  useEffect(() => {
    setRevealed({})
  }, [activeSource])

  // List keys for each environment in parallel; aggregate into a single list.
  const listQueries = useQueries({
    queries: sortedEnvironments.map((env) => ({
      enabled: sources.length > 0,
      queryFn: ({ signal }: { signal?: AbortSignal }) =>
        listConfigurationKeys(
          orgSlug,
          projectId,
          { environment: env.slug, source: activeSource },
          signal,
        ),
      queryKey: [
        'config-keys',
        orgSlug,
        projectId,
        activeSource,
        env.slug,
      ] as const,
      staleTime: 60 * 1000,
    })),
  })

  const isLoading = listQueries.some((q) => q.isLoading)
  const loadError = listQueries.find((q) => q.error)?.error

  const aggregated = useMemo(
    () =>
      aggregate(
        sortedEnvironments.map((env, idx) => ({
          envSlug: env.slug,
          keys: listQueries[idx]?.data ?? [],
        })),
      ),
    // listQueries is recreated each render; depend on each query's data.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [sortedEnvironments, ...listQueries.map((q) => q.data)],
  )

  // Fetch values for every key in each environment so the right pane can
  // render them inline. Secrets are returned in plaintext when the caller
  // has the `read_secrets` permission and are masked client-side.
  const valueQueries = useQueries({
    queries: sortedEnvironments.map((env, idx) => {
      const keys = listQueries[idx]?.data ?? []
      const keyNames = keys.map((k) => k.key)
      return {
        enabled: keyNames.length > 0,
        queryFn: () =>
          fetchConfigurationValues(orgSlug, projectId, keyNames, {
            environment: env.slug,
            source: activeSource,
          }),
        queryKey: [
          'config-values',
          orgSlug,
          projectId,
          activeSource,
          env.slug,
          keyNames,
        ] as const,
        staleTime: 60 * 1000,
      }
    }),
  })

  const valuesByEnv = useMemo(() => {
    const out: Record<string, Record<string, unknown>> = {}
    sortedEnvironments.forEach((env, idx) => {
      const data = valueQueries[idx]?.data
      if (!data) return
      const map: Record<string, unknown> = {}
      for (const v of data) map[v.key] = v.value
      out[env.slug] = map
    })
    return out
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sortedEnvironments, ...valueQueries.map((q) => q.data)])

  // A write wins over the server value until a later response has its key.
  const shownValuesByEnv = { ...valuesByEnv }
  for (const w of Object.values(writes)) {
    if (w.source !== activeSource) continue
    shownValuesByEnv[w.env] = {
      ...shownValuesByEnv[w.env],
      [w.key]: w.value,
    }
  }

  // Drop each write the server data now covers. A failed refetch keeps the
  // old ``dataUpdatedAt``, so the write stays.
  useEffect(() => {
    const covered = Object.entries(writes).filter(([, w]) => {
      const idx = envSlugs.indexOf(w.env)
      return (
        w.source === activeSource &&
        w.savedAt !== undefined &&
        (valueQueries[idx]?.dataUpdatedAt ?? 0) >= w.savedAt &&
        valuesByEnv[w.env]?.[w.key] !== undefined
      )
    })
    if (covered.length === 0) return
    setWrites((prev) => {
      const next = { ...prev }
      for (const [ref, w] of covered) {
        if (next[ref]?.id === w.id) delete next[ref]
      }
      return next
    })
  })

  const writeRef = (env: string, key: string) => `${activeSource}:${env}:${key}`

  const startWrite = (
    env: string,
    key: string,
    value: string,
    id = ++lastWriteId.current,
  ) => {
    const ref = writeRef(env, key)
    latestWrite.current[ref] = id
    setWrites((prev) => {
      const old = prev[ref]
      const saved =
        old?.savedAt === undefined
          ? old?.saved
          : { id: old.id, savedAt: old.savedAt, value: old.value }
      return {
        ...prev,
        [ref]: { env, id, key, saved, source: activeSource, value },
      }
    })
    return { id, ref }
  }

  // Records the result of a request. ``savedAt`` is absent if it failed.
  const settleWrite = (ref: string, { id, savedAt, value }: WriteValue) => {
    if (savedAt !== undefined && latestWrite.current[ref] === id) {
      flashWrite(`${ref}#${id}`)
    }
    setWrites((prev) => {
      const write = prev[ref]
      if (!write) return prev
      const next = { ...prev }
      if (write.id === id) {
        if (savedAt !== undefined) next[ref] = { ...write, savedAt }
        else if (write.saved)
          next[ref] = { ...write, ...write.saved, saved: undefined }
        else delete next[ref]
      } else if (savedAt !== undefined && (write.saved?.id ?? 0) < id) {
        next[ref] = { ...write, saved: { id, savedAt, value } }
      }
      return next
    })
  }

  // Per-env load state for the values query. The keys list can resolve
  // before its matching value fetch, so we surface this to EnvRow to
  // gate edit/reveal until each env's values are actually present —
  // otherwise an existing key briefly looks empty and a stray keystroke
  // could overwrite a value the user never saw.
  // ``q.fetchStatus === 'idle'`` is the disabled-query state (no keys
  // for this env yet) — treat that as "not loading" so empty envs
  // don't render a permanent skeleton.
  const valueLoadingFlags = valueQueries.map(
    (q) => q.fetchStatus !== 'idle' && (q.isLoading || q.data === undefined),
  )
  const valueLoadingByEnv = useMemo(() => {
    const out: Record<string, boolean> = {}
    sortedEnvironments.forEach((env, idx) => {
      out[env.slug] = Boolean(valueLoadingFlags[idx])
    })
    return out
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sortedEnvironments, ...valueLoadingFlags])

  const valueErrorByEnv: Record<string, boolean> = {}
  sortedEnvironments.forEach((env, idx) => {
    valueErrorByEnv[env.slug] = Boolean(valueQueries[idx]?.isError)
  })

  const filtered = useMemo(() => {
    const q = filter.trim().toLowerCase()
    if (!q) return aggregated
    return aggregated.filter((p) => p.key.toLowerCase().includes(q))
  }, [aggregated, filter])

  // The plugin strips its `path_prefix` from every key it returns, so the
  // longest common prefix across the key set only finds structure *inside*
  // the prefix. Display the resolved prefix when the plugin reports one and
  // fall back to the derived value otherwise.
  const derivedPrefix = useMemo(
    () => commonPrefix(aggregated.map((a) => a.key)),
    [aggregated],
  )
  // For list-row truncation we need a prefix that actually matches the
  // keys, so use the derived value there.
  const prefix = derivedPrefix
  const displayPrefix = configuredPrefix?.prefix || derivedPrefix

  const selected = useMemo(
    // Fall back to the first key when ``?key=`` is absent or stale.
    () =>
      aggregated.find((a) => a.key === selectedKey) ?? aggregated[0] ?? null,
    [aggregated, selectedKey],
  )

  const selectedTypeOverride: DataType | null =
    typeOverride && selected && typeOverride.key === selected.key
      ? typeOverride.type
      : null

  const effectiveSelectedType: DataType =
    selectedTypeOverride ??
    (selected?.secret ? 'secret' : (selected?.data_type ?? 'string'))

  const duplicateBlocked = selected
    ? duplicateBlockedReason({
        environments: sortedEnvironments,
        key: selected,
        valueErrorByEnv,
        valueLoadingByEnv,
        valuesByEnv: shownValuesByEnv,
      })
    : null

  // Enters create mode with an empty draft.
  const startCreate = () => {
    setDraft({
      data_type: 'string',
      key: prefix,
      values: Object.fromEntries(envSlugs.map((s) => [s, ''])),
    })
    setMode('create')
  }

  const startDuplicate = () => {
    if (!selected) return
    if (duplicateBlocked) {
      toast.error(duplicateBlocked)
      return
    }
    setDraft({
      data_type: effectiveSelectedType,
      key: prefix,
      targets: envSlugs.filter((s) => Boolean(selected.envs[s])),
      values: Object.fromEntries(
        envSlugs.map((s) => [
          s,
          selected.envs[s]
            ? (shownValuesByEnv[s]?.[selected.key] as string)
            : '',
        ]),
      ),
    })
    setMode('create')
  }

  const setMutation = useMutation({
    mutationFn: ({
      data_type,
      environment,
      key,
      secret,
      source,
      value,
    }: {
      data_type: DataType
      environment: string
      id: number
      key: string
      ref: string
      secret: boolean
      source: string | undefined
      value: string
    }) =>
      setConfigurationValue(
        orgSlug,
        projectId,
        key,
        { data_type, secret, value },
        { environment, source },
      ),
    onError: (err, vars) => {
      settleWrite(vars.ref, { id: vars.id, value: vars.value })
      toast.error(extractApiErrorDetail(err) ?? 'Failed to save value')
    },
    onSuccess: (_, vars) => {
      const savedAt = Date.now()
      // Invalidate both the keys list (in case data_type/secret flipped)
      // *and* the per-env values so EnvRow rehydrates from fresh data on
      // blur instead of snapping back to a stale cached value.
      void Promise.all([
        queryClient.invalidateQueries({
          queryKey: [
            'config-keys',
            orgSlug,
            projectId,
            vars.source,
            vars.environment,
          ],
        }),
        queryClient.invalidateQueries({
          queryKey: [
            'config-values',
            orgSlug,
            projectId,
            vars.source,
            vars.environment,
          ],
        }),
      ]).then(() =>
        settleWrite(vars.ref, { id: vars.id, savedAt, value: vars.value }),
      )
      // A save adds a version, and a blur save can land while the
      // history dialog is open.
      void queryClient.invalidateQueries({
        queryKey: [
          'config-history',
          orgSlug,
          projectId,
          vars.source,
          vars.environment,
        ],
      })
    },
  })

  const deleteMutation = useMutation({
    mutationFn: async ({
      key,
      source,
    }: {
      key: string
      source: string | undefined
    }) => {
      // Delete from every environment where the key is set.
      const targets = envSlugs.filter(
        (slug) => aggregated.find((a) => a.key === key)?.envs[slug],
      )
      await Promise.all(
        targets.map((env) =>
          deleteConfigurationKey(orgSlug, projectId, key, {
            environment: env,
            source,
          }),
        ),
      )
    },
    onError: (err) => {
      toast.error(extractApiErrorDetail(err) ?? 'Failed to delete key')
    },
    onSuccess: (_, { key, source }) => {
      toast.success(`Key "${key}" deleted`)
      setConfirmDelete(null)
      setSelectedKey(null)
      setWrites((prev) =>
        Object.fromEntries(
          Object.entries(prev).filter(
            ([, w]) => w.key !== key || w.source !== source,
          ),
        ),
      )
      void queryClient.invalidateQueries({
        queryKey: ['config-keys', orgSlug, projectId],
      })
    },
  })

  const toggleReveal = (envSlug: string, key: string) => {
    const ref = `${envSlug}::${key}`
    setRevealed((prev) => {
      const next = { ...prev }
      if (next[ref]) delete next[ref]
      else next[ref] = true
      return next
    })
  }

  const handleCommitValue = (envSlug: string, value: string) => {
    if (!selected) return
    // Not in ``onMutate``: that runs late, and the field shows the old value.
    setMutation.mutate({
      ...startWrite(envSlug, selected.key, value),
      data_type: selected.data_type,
      environment: envSlug,
      key: selected.key,
      secret: selected.secret,
      source: activeSource,
      value,
    })
  }

  const handleCommitType = (newType: DataType) => {
    if (!selected) return
    // Optimistic override so the segmented control reflects the click
    // immediately, before the round-trip lands.
    setTypeOverride({ key: selected.key, type: newType })
    const targets = envSlugs.filter((slug) => selected.envs[slug])
    if (targets.length === 0) {
      flashSaved()
      return
    }
    Promise.all(
      targets.map(async (env) => {
        const cached =
          (shownValuesByEnv[env]?.[selected.key] as string | undefined) ?? ''
        const { id, ref } = startWrite(env, selected.key, cached)
        try {
          await setConfigurationValue(
            orgSlug,
            projectId,
            selected.key,
            {
              data_type: newType,
              secret: newType === 'secret',
              value: cached,
            },
            { environment: env, source: activeSource },
          )
        } catch (err) {
          settleWrite(ref, { id, value: cached })
          throw err
        }
        settleWrite(ref, { id, savedAt: Date.now(), value: cached })
      }),
    )
      .then(() => {
        flashSaved()
        void queryClient.invalidateQueries({
          queryKey: ['config-keys', orgSlug, projectId],
        })
        void queryClient.invalidateQueries({
          queryKey: ['config-values', orgSlug, projectId],
        })
      })
      .catch((err) => {
        toast.error(extractApiErrorDetail(err) ?? 'Failed to change data type')
      })
      .finally(() => {
        setTypeOverride(null)
      })
  }

  const handleCreate = async () => {
    if (!draft.key.trim()) {
      toast.error('Key is required')
      return
    }
    // Duplicate drafts carry the source's environments so explicitly
    // empty values still save; hand-typed drafts derive them from text.
    const targets = envSlugs.filter(
      (slug) => draft.targets?.includes(slug) || draft.values[slug]?.trim(),
    )
    if (targets.length === 0) {
      toast.error('Set a value for at least one environment')
      return
    }
    // Taken now, so an edit made while the create runs is newer.
    const createId = ++lastWriteId.current
    let stored = false
    try {
      await Promise.all(
        targets.map((env) =>
          setConfigurationValue(
            orgSlug,
            projectId,
            draft.key.trim(),
            {
              data_type: draft.data_type,
              secret: draft.data_type === 'secret',
              value: draft.values[env],
            },
            { environment: env, source: activeSource },
          ),
        ),
      )
      const key = draft.key.trim()
      const savedAt = Date.now()
      stored = true
      targets.forEach((env) => {
        const value = draft.values[env]
        const ref = writeRef(env, key)
        // A newer edit keeps its value, with this one as its fallback.
        if ((latestWrite.current[ref] ?? 0) < createId) {
          startWrite(env, key, value, createId)
        }
        settleWrite(ref, { id: createId, savedAt, value })
      })
      // An existing key of the same name has cached values.
      void queryClient.invalidateQueries({
        queryKey: ['config-values', orgSlug, projectId],
      })
      // Wait for the key lists, or the pane falls back to another key.
      // Throws, so the form stays open while the key is not listed.
      await queryClient.invalidateQueries(
        { queryKey: ['config-keys', orgSlug, projectId] },
        { throwOnError: true },
      )
      toast.success(`Key "${key}" created`)
      setMode('view')
      if (mounted.current) setSelectedKey(key)
    } catch (err) {
      toast.error(
        stored
          ? 'The key was saved, but the key list did not refresh'
          : (extractApiErrorDetail(err) ?? 'Failed to create key'),
      )
    }
  }

  if (sources.length === 0) {
    return (
      <Card>
        <CardContent className="py-12 text-center">
          <CardTitle className="mb-2">No Configuration Plugin</CardTitle>
          <p className="text-secondary text-sm">
            No configuration plugin is assigned to this project. Configure
            plugins on the project type or in project settings.
          </p>
        </CardContent>
      </Card>
    )
  }

  return (
    <div className="space-y-3">
      {sources.length > 1 && (
        <div className="flex items-center gap-3">
          <span className="text-secondary text-sm">Source:</span>
          <div className="flex gap-2">
            {sources.map((s) => (
              <Button
                className={
                  activeSource === s.id
                    ? 'bg-amber-bg text-amber-text hover:bg-amber-bg'
                    : ''
                }
                key={s.id}
                onClick={() => setSource(s.id)}
                size="sm"
                variant="outline"
              >
                {s.label}
              </Button>
            ))}
          </div>
        </div>
      )}

      {displayPrefix && (
        <div className="text-secondary text-xs">
          <span className="text-tertiary">Prefix:</span>{' '}
          <span className="text-primary font-mono">{displayPrefix}</span>
        </div>
      )}

      {/* Group sets an inline `height: 100%`, which beats a height class,
          so the measured height goes through `style`. */}
      <Group
        className="border-primary bg-primary min-h-80 overflow-hidden rounded-lg border"
        defaultLayout={defaultLayout}
        elementRef={groupEl}
        onLayoutChanged={onLayoutChanged}
        orientation="horizontal"
        style={{ height: groupHeight }}
      >
        {/* LEFT pane: filter + key list */}
        <Panel
          className="border-primary bg-secondary flex min-h-0 flex-col"
          defaultSize="28%"
          id="list"
          maxSize="55%"
          minSize="18%"
        >
          <div className="border-primary flex h-14 shrink-0 items-center border-b px-3.5">
            <div className="relative flex w-full items-center">
              <Search
                aria-hidden
                className="text-tertiary pointer-events-none absolute left-3 size-3.5"
              />
              <Input
                className="h-8 pl-9 font-mono text-xs"
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Filter"
                value={filter}
              />
            </div>
          </div>
          {isLoading ? (
            <ParamListSkeleton />
          ) : loadError ? (
            <ConfigLoadError error={loadError} />
          ) : filtered.length === 0 ? (
            <div className="text-tertiary px-5 py-10 text-center text-sm">
              {emptyStateLabel(filter, sortedEnvironments.length > 0)}
            </div>
          ) : (
            <ParamList
              filter={filter}
              items={filtered}
              onSelect={(k) => {
                setSelectedKey(k)
                setMode('view')
              }}
              prefix={prefix}
              selectedKey={mode === 'create' ? null : (selected?.key ?? null)}
            />
          )}
        </Panel>

        <Separator className="hover:after:bg-amber-border focus-visible:after:bg-amber-border relative z-20 -mx-0.75 w-1.5 cursor-col-resize bg-transparent outline-none after:absolute after:inset-y-0 after:left-1/2 after:w-px after:-translate-x-1/2 after:bg-(--ds-border-primary) after:transition-colors" />

        {/* RIGHT pane */}
        <Panel
          className="bg-primary flex min-h-0 flex-col"
          id="detail"
          minSize="30%"
        >
          {mode === 'create' ? (
            <DetailPane
              draft={draft}
              environments={sortedEnvironments}
              isCreate
              onCancel={() => setMode('view')}
              onCreate={handleCreate}
              onDraftChange={setDraft}
              prefix={prefix}
              savedFlash={false}
            />
          ) : isLoading ? null : selected ? (
            // Wait for every environment's key list. Otherwise the fallback
            // key can change under an unsaved edit as later lists resolve.
            <DetailPane
              duplicateBlockedReason={duplicateBlocked}
              environments={sortedEnvironments}
              onAdd={startCreate}
              onCommitType={handleCommitType}
              onCommitValue={handleCommitValue}
              onDelete={() => setConfirmDelete(selected.key)}
              onDuplicate={startDuplicate}
              onShowHistory={
                supportsHistory
                  ? (env) => setHistoryFor({ env, key: selected.key })
                  : undefined
              }
              onToggleReveal={toggleReveal}
              prefix={prefix}
              revealed={revealed}
              savedFlash={savedFlash}
              selected={selected}
              typeOverride={selectedTypeOverride}
              valueLoadingByEnv={valueLoadingByEnv}
              valuesByEnv={shownValuesByEnv}
              writeStatus={(env) => {
                const ref = writeRef(env, selected.key)
                // The flash is per request, so a newer write hides it.
                return {
                  flash: Boolean(
                    flashedWrites[`${ref}#${latestWrite.current[ref]}`],
                  ),
                  written: Boolean(writes[ref]),
                }
              }}
            />
          ) : (
            <EmptyState onAdd={startCreate} />
          )}
        </Panel>
      </Group>

      <ConfirmDialog
        description={`Delete key "${confirmDelete ?? ''}" from every environment? This cannot be undone.${supportsHistory ? ' The version history of the key is also deleted.' : ''}`}
        onCancel={() => setConfirmDelete(null)}
        onConfirm={() => {
          if (confirmDelete)
            deleteMutation.mutate({ key: confirmDelete, source: activeSource })
        }}
        open={confirmDelete !== null}
        title="Delete Configuration Key"
      />

      {historyFor && (
        <ConfigHistoryDialog
          environment={historyFor.env}
          // Remount on a new scope, so a pending restore or a reveal
          // never carries over to another source, environment, or key.
          key={`${activeSource}:${historyFor.env.slug}:${historyFor.key}`}
          onClose={() => setHistoryFor(null)}
          orgSlug={orgSlug}
          paramKey={historyFor.key}
          projectId={projectId}
          source={activeSource}
        />
      )}
    </div>
  )
}

function aggregate(
  perEnv: Array<{ envSlug: string; keys: ConfigKeyResponse[] }>,
): AggregatedKey[] {
  const map = new Map<string, AggregatedKey>()
  for (const { envSlug, keys } of perEnv) {
    for (const k of keys) {
      const dt: DataType = DATA_TYPES.includes(k.data_type as DataType)
        ? (k.data_type as DataType)
        : 'string'
      let entry = map.get(k.key)
      if (!entry) {
        entry = {
          data_type: dt,
          envs: {},
          key: k.key,
          last_modified: k.last_modified,
          secret: k.secret,
        }
        map.set(k.key, entry)
      }
      entry.envs[envSlug] = {
        data_type: dt,
        last_modified: k.last_modified,
        secret: k.secret,
      }
      // Promote the most recent last_modified across envs for the key card.
      if (
        k.last_modified &&
        (!entry.last_modified || k.last_modified > entry.last_modified)
      ) {
        entry.last_modified = k.last_modified
      }
      entry.secret = entry.secret || k.secret
      entry.data_type = dt
    }
  }
  return Array.from(map.values()).sort((a, b) => a.key.localeCompare(b.key))
}

function commonPrefix(keys: string[]): string {
  if (keys.length === 0) return ''
  const segs = keys[0].split('/')
  let prefix = ''
  for (let i = 0; i < segs.length; i++) {
    const candidate = (prefix ? prefix + '/' : '') + segs[i]
    if (keys.every((k) => k === candidate || k.startsWith(candidate + '/'))) {
      prefix = candidate
    } else {
      break
    }
  }
  // Only collapse a prefix if it's at least 3 segments deep — otherwise the
  // collapsed view hides too little to be worth the indirection.
  if (prefix.split('/').filter(Boolean).length < COMMON_PREFIX_MIN_DEPTH) {
    return ''
  }
  return prefix.endsWith('/') ? prefix : prefix + '/'
}

function ConfigLoadError({ error }: { error: unknown }) {
  // FastAPI's identity_required 401 has detail = {error, plugin_id, start_url}
  const detail =
    error instanceof ApiError && error.status === 401
      ? apiErrorDetail<{ plugin_id?: string }>(error, 'identity_required')
      : undefined
  const isIdentityRequired = detail !== undefined
  const pluginId = detail?.plugin_id

  if (isIdentityRequired) {
    return (
      <div className="space-y-2 px-5 py-10 text-center text-sm">
        <div className="text-primary">Connect your account to continue</div>
        <div className="text-tertiary text-xs">
          The configuration plugin needs an authenticated identity for your
          user.
        </div>
        <Link
          className="text-amber-text inline-flex items-center text-xs font-medium hover:underline"
          to={
            pluginId
              ? `${settingsPath('connections')}?connect=${encodeURIComponent(pluginId)}`
              : settingsPath('connections')
          }
        >
          Connect now →
        </Link>
      </div>
    )
  }

  const isUnavailable = error instanceof ApiError && error.status === 503
  return (
    <div className="space-y-1 px-5 py-10 text-center text-sm">
      <div className="text-danger">
        {isUnavailable
          ? 'Configuration plugin is not available'
          : 'Failed to load configuration keys'}
      </div>
      <div className="text-tertiary text-xs">
        {extractApiErrorDetail(error)}
      </div>
    </div>
  )
}

function DetailPane({
  draft,
  duplicateBlockedReason,
  environments,
  isCreate,
  onAdd,
  onCancel,
  onCommitType,
  onCommitValue,
  onCreate,
  onDelete,
  onDraftChange,
  onDuplicate,
  onShowHistory,
  onToggleReveal,
  prefix,
  revealed,
  savedFlash,
  selected,
  typeOverride,
  valueLoadingByEnv,
  valuesByEnv,
  writeStatus,
}: DetailPaneProps) {
  const duplicateHintId = useId()
  // Defensively force `secret` to win over `data_type` so the picker
  // reflects what the lock icon already conveys in the list.
  const liveType: DataType = isCreate
    ? draft!.data_type
    : selected?.secret
      ? 'secret'
      : (selected?.data_type ?? 'string')
  const currentType: DataType =
    !isCreate && typeOverride ? typeOverride : liveType

  const currentKey = isCreate ? draft!.key : (selected?.key ?? '')
  const showsPrefix = prefix && currentKey.startsWith(prefix)
  const keyTail = showsPrefix ? currentKey.slice(prefix.length) : currentKey

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* Header: type segmented + saved + add */}
      <div className="border-primary flex h-14 shrink-0 items-center gap-2 border-b px-6">
        <SegmentedControl
          ariaLabel="Type"
          onValueChange={(v) => {
            const t = v as DataType
            if (isCreate) {
              onDraftChange?.({ ...draft!, data_type: t })
            } else {
              onCommitType?.(t)
            }
          }}
          value={currentType}
        >
          {DATA_TYPES.map((t) => (
            <SegmentedControlItem key={t} value={t}>
              {t === 'secret' && <Lock className="size-2.5" />}
              {DATA_TYPE_LABELS[t]}
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
        <div className="flex-1" />
        {savedFlash && (
          <span className="text-success inline-flex items-center gap-1 text-xs">
            <Check className="size-3" /> Saved
          </span>
        )}
        {!isCreate && onDuplicate && (
          <IconTooltip
            label={
              duplicateBlockedReason ??
              "Copy this parameter's type and values into a new key"
            }
          >
            {/* A span, so the tooltip also shows on a disabled button. */}
            <span
              className="inline-flex"
              tabIndex={duplicateBlockedReason ? 0 : -1}
            >
              <Button
                aria-describedby={duplicateHintId}
                disabled={Boolean(duplicateBlockedReason)}
                onClick={onDuplicate}
                size="sm"
                variant="outline"
              >
                <CopyPlus className="size-3" /> Duplicate
              </Button>
              <span className="sr-only" id={duplicateHintId}>
                {duplicateBlockedReason ??
                  "Copy this parameter's type and values into a new key"}
              </span>
            </span>
          </IconTooltip>
        )}
        {!isCreate && onAdd && (
          <Button onClick={onAdd} size="sm">
            <Plus className="size-3" /> Add parameter
          </Button>
        )}
      </div>

      {/* Name */}
      <div className="border-primary border-b px-6 py-4">
        <div className="text-overline text-tertiary mb-1.5 uppercase">Name</div>
        <div className="border-secondary bg-primary flex items-stretch overflow-hidden rounded-md border">
          {prefix && (
            <span className="border-primary bg-secondary text-tertiary inline-flex items-center border-r px-2.5 font-mono text-xs whitespace-nowrap">
              {prefix}
            </span>
          )}
          {isCreate ? (
            <Input
              autoFocus
              className="text-primary h-9 flex-1 rounded-none border-0 bg-transparent font-mono text-xs focus-visible:ring-0 focus-visible:ring-offset-0"
              onChange={(e) =>
                onDraftChange?.({
                  ...draft!,
                  key: (showsPrefix ? prefix : '') + e.target.value,
                })
              }
              placeholder="component/setting/name"
              value={keyTail}
            />
          ) : (
            <span className="text-primary flex-1 px-3 py-2 font-mono text-xs">
              {keyTail || currentKey}
            </span>
          )}
        </div>
      </div>

      {/* Body: env rows. The grid lives on the parent so the env-label
          column auto-sizes to the widest label across all rows. */}
      <div className="flex-1 overflow-y-auto px-6 py-5">
        <div className="grid grid-cols-[max-content_1fr] items-start gap-x-4 gap-y-3.5">
          {environments.map((env) => {
            const envValue = isCreate
              ? (draft!.values[env.slug] ?? '')
              : ((valuesByEnv?.[env.slug]?.[currentKey] as
                  | string
                  | undefined) ?? undefined)
            const status = isCreate ? undefined : writeStatus?.(env.slug)
            const isSet =
              !isCreate && Boolean(selected?.envs[env.slug] || status?.written)
            // Treat the row as loading when the env claims this key is
            // set but its value query hasn't landed yet — that's the
            // window where an editable input could overwrite a value
            // the user never saw.
            const isLoadingValue =
              isSet &&
              envValue === undefined &&
              Boolean(valueLoadingByEnv?.[env.slug])
            return (
              <EnvRow
                dataType={currentType}
                env={env}
                isCreate={Boolean(isCreate)}
                isLoadingValue={isLoadingValue}
                isSecret={
                  isCreate
                    ? currentType === 'secret'
                    : Boolean(
                        selected?.envs[env.slug]?.secret ?? selected?.secret,
                      )
                }
                isSet={isSet}
                // Remount on a key change, so an unsaved edit is dropped
                // and never committed to the newly selected key.
                key={`${selected?.key ?? ''}:${env.slug}`}
                onCommit={(v) => {
                  if (isCreate) {
                    onDraftChange?.({
                      ...draft!,
                      values: { ...draft!.values, [env.slug]: v },
                    })
                  } else {
                    onCommitValue?.(env.slug, v)
                  }
                }}
                onShowHistory={
                  isSet && onShowHistory ? () => onShowHistory(env) : undefined
                }
                onToggleReveal={() => onToggleReveal?.(env.slug, currentKey)}
                revealed={
                  !isCreate && Boolean(revealed?.[`${env.slug}::${currentKey}`])
                }
                saved={Boolean(status?.flash)}
                value={envValue}
              />
            )
          })}
        </div>
      </div>

      {/* Footer */}
      <div className="border-primary flex shrink-0 items-center gap-2 border-t px-6 py-3">
        {isCreate ? (
          <>
            <div className="flex-1" />
            <Button onClick={onCancel} size="sm" variant="outline">
              Cancel
            </Button>
            <Button onClick={onCreate} size="sm">
              <Plus className="size-3" /> Save
            </Button>
          </>
        ) : (
          <>
            <Button
              className="text-danger hover:text-danger"
              onClick={onDelete}
              size="sm"
              variant="ghost"
            >
              <Trash2 className="size-3" /> Delete parameter
            </Button>
            <div className="flex-1" />
            {selected?.last_modified && (
              <span className="text-tertiary text-xs">
                Last modified{' '}
                {parseServerTs(selected.last_modified).toLocaleString()}
              </span>
            )}
          </>
        )}
      </div>
    </div>
  )
}

function duplicateBlockedReason({
  environments,
  key,
  valueErrorByEnv,
  valueLoadingByEnv,
  valuesByEnv,
}: DuplicateGateInput): null | string {
  const targets = environments.filter((env) => key.envs[env.slug])
  if (targets.length === 0) return 'This parameter has no values to copy'
  const names = (envs: Environment[]) => envs.map((e) => e.name).join(', ')
  if (targets.some((env) => valueLoadingByEnv[env.slug])) {
    return 'Values are still loading'
  }
  const failed = targets.filter((env) => valueErrorByEnv[env.slug])
  if (failed.length > 0) {
    return `Values failed to load for ${names(failed)}`
  }
  const unreadable = targets.filter(
    (env) => typeof valuesByEnv[env.slug]?.[key.key] !== 'string',
  )
  if (unreadable.length > 0) {
    return key.secret
      ? `Secret values are not readable for ${names(unreadable)}`
      : `Values are unavailable for ${names(unreadable)}`
  }
  return null
}

function EmptyState({ onAdd }: { onAdd: () => void }) {
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-3 p-10 text-center">
      <Settings2 aria-hidden className="text-tertiary size-7" />
      <div className="text-secondary text-sm">
        Select a parameter to view its values.
      </div>
      <Button onClick={onAdd} size="sm" variant="outline">
        <Plus className="size-3" /> Add parameter
      </Button>
    </div>
  )
}

// Message for the empty key list. A project with no environments never
// runs a per-environment query, so distinguish that from a project whose
// environments simply have no keys yet.
function emptyStateLabel(filter: string, hasEnvironments: boolean): string {
  const normalizedFilter = filter.trim()
  if (normalizedFilter) return `No parameters match "${normalizedFilter}"`
  if (!hasEnvironments) {
    return 'No environments are configured for this project, so there is nothing to read.'
  }
  return 'No configuration keys yet.'
}

function EnvRow({
  dataType,
  env,
  isCreate,
  isLoadingValue,
  isSecret,
  isSet,
  onCommit,
  onShowHistory,
  onToggleReveal,
  revealed,
  saved,
  value,
}: EnvRowProps) {
  const { isDarkMode } = useTheme()
  const chip = env.label_color
    ? deriveChipColors(env.label_color, isDarkMode)
    : null

  const [local, setLocal] = useState(value ?? '')
  const [focused, setFocused] = useState(false)
  const initialRef = useRef(value ?? '')

  useEffect(() => {
    if (!focused) {
      setLocal(value ?? '')
      initialRef.current = value ?? ''
    }
  }, [value, focused])

  const handleBlur = () => {
    setFocused(false)
    if (local !== initialRef.current) {
      onCommit(local)
      initialRef.current = local
    }
  }

  // Mask whenever the param is flagged secret OR the value embeds URL
  // credentials — non-secret string_list params often hold connection
  // strings (rabbitmq, postgres) whose passwords still shouldn't be shown
  // in plain text. The eye toggle reveals on demand either way.
  const looksSensitive = !isCreate && containsCredentials(local)
  const sensitive = isSecret || looksSensitive
  const shouldMask =
    !isCreate && sensitive && !revealed && !focused && (isSet || Boolean(local))
  const placeholder = isLoadingValue
    ? 'Loading…'
    : isCreate
      ? 'Optional'
      : isSet
        ? ''
        : 'Not set'
  const display = isLoadingValue
    ? ''
    : shouldMask
      ? maskSecret(local)
      : focused || revealed || isCreate
        ? local
        : (local ?? '')

  const showRevealButton =
    !isCreate && !isLoadingValue && sensitive && (isSet || Boolean(local))

  return (
    <>
      <div className="pt-2">
        <span
          className="inline-flex h-6 items-center rounded-md px-2 text-xs font-medium whitespace-nowrap"
          style={
            chip
              ? {
                  backgroundColor: chip.bg,
                  color: chip.fg,
                }
              : undefined
          }
        >
          {env.name}
        </span>
      </div>
      {/* Session replay never records a secret value (lib/posthog.ts). */}
      <div
        className="flex items-start gap-1.5"
        data-ph-no-capture={sensitive || undefined}
      >
        {dataType === 'string_list' ? (
          <Textarea
            className={cn(
              'block min-h-0 w-full resize-y rounded-md border bg-transparent px-3 py-2 font-mono text-xs leading-relaxed text-primary transition-colors focus-visible:ring-0 focus-visible:ring-offset-0 disabled:cursor-wait disabled:opacity-100',
              focused
                ? 'border-amber-border bg-primary ring-2 ring-amber-border/30'
                : 'border-transparent hover:bg-tertiary',
              isLoadingValue && 'animate-pulse cursor-wait',
            )}
            disabled={isLoadingValue}
            onBlur={handleBlur}
            onChange={(e) => {
              if (!shouldMask && !isLoadingValue) setLocal(e.target.value)
            }}
            onFocus={() => setFocused(true)}
            placeholder={placeholder}
            rows={2}
            value={display}
          />
        ) : (
          <Input
            className={cn(
              'block h-9 w-full rounded-md border bg-transparent px-3 py-0 font-mono text-xs text-primary transition-colors focus-visible:ring-0 focus-visible:ring-offset-0 disabled:cursor-wait disabled:opacity-100',
              focused
                ? 'border-amber-border bg-primary ring-2 ring-amber-border/30'
                : 'border-transparent hover:bg-tertiary',
              isLoadingValue && 'animate-pulse cursor-wait',
            )}
            disabled={isLoadingValue}
            keepLeadingSpace
            onBlur={handleBlur}
            onChange={(e) => {
              if (!shouldMask && !isLoadingValue) setLocal(e.target.value)
            }}
            onFocus={() => setFocused(true)}
            placeholder={placeholder}
            value={display}
          />
        )}
        <span aria-live="polite" className="relative h-9 w-4 shrink-0">
          <SavedIndicator className="right-0" show={Boolean(saved)} />
          {saved && <span className="sr-only">{env.name} saved</span>}
        </span>
        {showRevealButton && (
          <Button
            aria-label={revealed ? 'Hide value' : 'Reveal value'}
            className="mt-0.5 h-7 px-1.5"
            onClick={onToggleReveal}
            size="sm"
            type="button"
            variant="ghost"
          >
            {revealed ? (
              <EyeOff className="size-3" />
            ) : (
              <Eye className="size-3" />
            )}
          </Button>
        )}
        {onShowHistory && (
          <IconTooltip label="History">
            <Button
              aria-label={`Show history for ${env.name}`}
              className="mt-0.5 h-7 px-1.5"
              onClick={onShowHistory}
              size="sm"
              type="button"
              variant="ghost"
            >
              <History className="size-3" />
            </Button>
          </IconTooltip>
        )}
      </div>
    </>
  )
}

function Highlight({ q, text }: { q: string; text: string }) {
  if (!q) return <>{text}</>
  const idx = text.toLowerCase().indexOf(q.toLowerCase())
  if (idx < 0) return <>{text}</>
  return (
    <>
      {text.slice(0, idx)}
      <mark className="bg-amber-border/25 rounded-sm px-0 text-inherit">
        {text.slice(idx, idx + q.length)}
      </mark>
      {text.slice(idx + q.length)}
    </>
  )
}

function ParamList({
  filter,
  items,
  onSelect,
  prefix,
  selectedKey,
}: ParamListProps) {
  return (
    <div className="flex-1 overflow-y-auto">
      {items.map((p) => {
        const isSelected = p.key === selectedKey
        const display =
          prefix && p.key.startsWith(prefix)
            ? p.key.slice(prefix.length)
            : p.key
        return (
          <IconTooltip key={p.key} label={p.key} side="right">
            <Button
              aria-label={p.key}
              className={cn(
                'h-auto w-full justify-start gap-2.5 rounded-none border-b border-primary px-3.5 py-2.5 text-left font-normal whitespace-normal last:border-b-0',
                isSelected
                  ? 'bg-amber-bg hover:bg-amber-bg'
                  : 'hover:bg-tertiary',
              )}
              onClick={() => onSelect(p.key)}
              style={{
                borderLeft: isSelected
                  ? '2px solid var(--background-color-action)'
                  : '2px solid transparent',
              }}
              variant="ghost"
            >
              <span
                className={cn(
                  'flex-1 overflow-hidden font-mono text-xs text-ellipsis whitespace-nowrap',
                  isSelected ? 'text-amber-text' : 'text-primary',
                  isSelected && 'font-medium',
                )}
                style={{ direction: 'rtl', textAlign: 'left' }}
              >
                <span
                  style={{ direction: 'ltr', unicodeBidi: 'bidi-override' }}
                >
                  <Highlight q={filter} text={display} />
                </span>
              </span>
              {p.secret && (
                <Lock aria-hidden className="text-tertiary size-3" />
              )}
            </Button>
          </IconTooltip>
        )
      })}
    </div>
  )
}

// Footprint-matched skeleton for the key list while the first
// environment's keys are still loading. Mirrors `ParamList` rows: a
// flex row per key with a mono-width key bar. Purely presentational.
function ParamListSkeleton({ rows = 10 }: { rows?: number }) {
  return (
    <div aria-busy className="flex-1 overflow-y-auto">
      {Array.from({ length: rows }, (_, i) => (
        <div
          className="border-primary flex items-center gap-2.5 border-b px-3.5 py-2.5 last:border-b-0"
          key={i}
        >
          <Sk line w={`${45 + ((i * 23) % 45)}%`} />
        </div>
      ))}
    </div>
  )
}
