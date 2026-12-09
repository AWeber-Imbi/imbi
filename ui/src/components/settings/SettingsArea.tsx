import { type ComponentType, useEffect, useState } from 'react'

import { Link, Navigate, useLocation, useParams } from 'react-router-dom'

import { AgentRunners } from '@/components/admin/AgentRunners'
import { AIModelsManagement } from '@/components/admin/AIModelsManagement'
import { AuthProvidersManagement } from '@/components/admin/AuthProvidersManagement'
import { BlueprintManagement } from '@/components/admin/BlueprintManagement'
import { DefaultSettingsManagement } from '@/components/admin/DefaultSettingsManagement'
import { DocumentTemplateManagement } from '@/components/admin/DocumentTemplateManagement'
import { EgressDestinationManagement } from '@/components/admin/EgressDestinationManagement'
import { EnvironmentManagement } from '@/components/admin/EnvironmentManagement'
import { IntegrationsManagement } from '@/components/admin/integrations/IntegrationsManagement'
import { LinkDefinitionManagement } from '@/components/admin/LinkDefinitionManagement'
import { MaintenanceManagement } from '@/components/admin/MaintenanceManagement'
import { McpServerManagement } from '@/components/admin/McpServerManagement'
import { MemberManagement } from '@/components/admin/MemberManagement'
import { OrganizationManagement } from '@/components/admin/OrganizationManagement'
import { PluginsManagement } from '@/components/admin/PluginsManagement'
import { ProjectTypeManagement } from '@/components/admin/ProjectTypeManagement'
import { ReleasePeriodManagement } from '@/components/admin/ReleasePeriodManagement'
import { RoleManagement } from '@/components/admin/RoleManagement'
import { ScoringPolicyManagement } from '@/components/admin/ScoringPolicyManagement'
import { SecretsManagement } from '@/components/admin/secrets/SecretsManagement'
import { ServiceAccountManagement } from '@/components/admin/ServiceAccountManagement'
import { ServicePromptTab } from '@/components/admin/ServicePromptTab'
import { TagManagement } from '@/components/admin/TagManagement'
import { TeamManagement } from '@/components/admin/TeamManagement'
import { UserManagement } from '@/components/admin/UserManagement'
import { Webhooks } from '@/components/admin/Webhooks'
import { PlatformPage } from '@/components/agents/PlatformPage'
import { PromptLibrary } from '@/components/prompts/PromptLibrary'
import { PromptOrgContext } from '@/components/prompts/promptOrg'
import { SwarmSourcesPage } from '@/components/swarms/sources/SwarmSourcesPage'
import { Input } from '@/components/ui/input'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useNavAccess } from '@/hooks/useNavAccess'
import { canSee, SETTINGS_PAGES, type SettingsPage } from '@/lib/nav'

import { SettingsAccount } from './SettingsAccount'
import { SettingsApiKeys } from './SettingsApiKeys'
import { SettingsConnections } from './SettingsConnections'
import { SettingsActionsSlot } from './SettingsCreateButton'
import { SettingsSecurity } from './SettingsSecurity'

// The page of each Settings entry, by the entry's id. The ids come from
// SETTINGS_PAGES in lib/nav.ts; the test checks that each has a page.
export const SETTINGS_COMPONENTS: Record<string, ComponentType> = {
  account: SettingsAccount,
  'agent-platform': PlatformPage,
  'ai-models': AIModelsManagement,
  'api-keys': SettingsApiKeys,
  assistant: () => (
    <ServicePromptTab label="Assistant" service="imbi-assistant" />
  ),
  blueprints: BlueprintManagement,
  connections: SettingsConnections,
  'default-prompts': PromptLibrary,
  'default-settings': DefaultSettingsManagement,
  'document-templates': DocumentTemplateManagement,
  egress: EgressDestinationManagement,
  environments: EnvironmentManagement,
  integrations: IntegrationsManagement,
  'link-definitions': LinkDefinitionManagement,
  maintenance: MaintenanceManagement,
  'mcp-servers': McpServerManagement,
  members: MemberManagement,
  oauth: AuthProvidersManagement,
  organizations: OrganizationManagement,
  plugins: PluginsManagement,
  'project-types': ProjectTypeManagement,
  'release-periods': ReleasePeriodManagement,
  roles: RoleManagement,
  runners: AgentRunners,
  'scoring-policies': ScoringPolicyManagement,
  secrets: SecretsManagement,
  security: SettingsSecurity,
  'service-accounts': ServiceAccountManagement,
  slackbot: () => <ServicePromptTab label="Slackbot" service="imbi-slackbot" />,
  'swarm-sources': SwarmSourcesPage,
  tags: TagManagement,
  teams: TeamManagement,
  users: UserManagement,
  webhooks: Webhooks,
}

/**
 * Settings: one sidebar with the Personal, Organization and Platform
 * pages the user can open, and the page in the URL
 * (`/settings/<scope>/<page>[/<slug>[/<action>]]`).
 */
export function SettingsArea() {
  const { scope, section, slug } = useParams<{
    scope?: string
    section?: string
    slug?: string
  }>()
  const { search } = useLocation()
  const access = useNavAccess()
  const { selectedOrganization } = useOrganization()
  const [filter, setFilter] = useState('')
  const [actions, setActions] = useState<HTMLDivElement | null>(null)
  const visible = SETTINGS_PAGES.filter((p) => canSee(p.gate, access))
  const current = visible.find((p) => p.scope === scope && p.id === section)

  useEffect(() => {
    window.scrollTo({ behavior: 'instant', top: 0 })
  }, [section])

  if (!current) {
    // An unknown page, or one the user cannot open: the first one.
    return <Navigate replace to={{ pathname: visible[0].path, search }} />
  }
  const Content = SETTINGS_COMPONENTS[current.id]
  const orgSlug = selectedOrganization?.slug ?? null
  const text = filter.trim().toLowerCase()
  const shown = text
    ? visible.filter((p) => p.label.toLowerCase().includes(text))
    : visible

  return (
    <div className="flex">
      <aside className="border-tertiary bg-primary sticky top-(--app-top) h-[calc(100vh-var(--app-top))] w-64 shrink-0 overflow-y-auto border-r px-3 py-4">
        <Input
          aria-label="Find a setting"
          className="mb-3 h-8 text-sm"
          onChange={(e) => setFilter(e.target.value)}
          placeholder="Find a setting"
          value={filter}
        />
        <nav aria-label="Settings">
          <Scope
            current={current}
            pages={shown.filter((p) => p.scope === 'personal')}
            title="Personal"
          />
          <Scope
            current={current}
            pages={shown.filter((p) => p.scope === 'organization')}
            title={`Organization · ${selectedOrganization?.name ?? ''}`}
          />
          <Scope
            current={current}
            pages={shown.filter((p) => p.scope === 'platform')}
            title="Platform · admins"
          />
        </nav>
      </aside>
      <div className="min-w-0 flex-1 p-8">
        <div className="mb-6 flex min-h-10 items-center gap-3">
          <h1 className="text-primary text-xl font-semibold">
            {slug ? (
              <Link className="hover:text-amber-text" to={current.path}>
                {current.label}
              </Link>
            ) : (
              current.label
            )}
          </h1>
          {/* SettingsCreateButton renders the page's create button here. */}
          <div className="ml-auto flex gap-2" ref={setActions} />
        </div>
        {current.scope === 'organization' && !orgSlug ? (
          <p className="text-tertiary py-12 text-center">
            Select an organization to manage {current.label.toLowerCase()}.
          </p>
        ) : (
          // An organization page reads its organization from the prompt
          // context; a platform page gets null, which means the defaults.
          // The key resets a page when the organization changes.
          <PromptOrgContext.Provider
            value={current.scope === 'organization' ? orgSlug : null}
          >
            <SettingsActionsSlot.Provider value={actions}>
              <Content key={`${current.id}:${orgSlug ?? ''}`} />
            </SettingsActionsSlot.Provider>
          </PromptOrgContext.Provider>
        )}
      </div>
    </div>
  )
}

/** One scope of the sidebar: its groups in registry order, pages A-Z. */
function Scope({
  current,
  pages,
  title,
}: {
  current: SettingsPage
  pages: SettingsPage[]
  title: string
}) {
  if (pages.length === 0) return null
  const groups = [...new Set(pages.map((p) => p.group ?? ''))]
  return (
    <div className="pb-4">
      <h2 className="text-tertiary px-2 pt-2 pb-1 text-[11px] font-semibold tracking-wider uppercase">
        {title}
      </h2>
      {groups.map((group) => (
        <div className="pb-1" key={group}>
          {group && (
            <h3 className="text-tertiary px-2 pt-2 pb-0.5 text-xs">{group}</h3>
          )}
          {pages
            .filter((p) => (p.group ?? '') === group)
            .sort((a, b) => a.label.localeCompare(b.label))
            .map((p) => (
              <Link
                aria-current={p === current ? 'page' : undefined}
                className={`block rounded-md px-2 py-1.5 text-sm ${
                  p === current
                    ? 'bg-amber-bg text-amber-text font-medium'
                    : 'text-secondary hover:bg-secondary hover:text-primary'
                }`}
                key={p.path}
                to={p.path}
              >
                {p.label}
              </Link>
            ))}
        </div>
      ))}
    </div>
  )
}
