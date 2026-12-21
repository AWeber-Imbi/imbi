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
import { OrderOfWorkSettings } from '@/components/admin/OrderOfWorkSettings'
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
import { OrgMemoryPage } from '@/components/memory/OrgMemoryPage'
import { PageActionsSlot } from '@/components/PageActions'
import { PromptLibrary } from '@/components/prompts/PromptLibrary'
import { PromptOrgContext } from '@/components/prompts/promptOrg'
import { SideNav } from '@/components/SideNav'
import { SwarmSourcesPage } from '@/components/swarms/sources/SwarmSourcesPage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useNavAccess } from '@/hooks/useNavAccess'
import { useUiPreferences } from '@/hooks/useUiPreferences'
import { canSee, SETTINGS_PAGES } from '@/lib/nav'

import { SettingsAccount } from './SettingsAccount'
import { SettingsApiKeys } from './SettingsApiKeys'
import { SettingsAppearance } from './SettingsAppearance'
import { SettingsAvailability } from './SettingsAvailability'
import { SettingsConnections } from './SettingsConnections'
import { SettingsNav } from './SettingsNav'
import { SettingsSecurity } from './SettingsSecurity'
import { SettingsShortcuts } from './SettingsShortcuts'

// The page of each Settings entry, by the entry's id. The ids come from
// SETTINGS_PAGES in lib/nav.ts; the test checks that each has a page.
export const SETTINGS_COMPONENTS: Record<string, ComponentType> = {
  account: SettingsAccount,
  'agent-platform': PlatformPage,
  'ai-models': AIModelsManagement,
  'api-keys': SettingsApiKeys,
  appearance: SettingsAppearance,
  assistant: () => (
    <ServicePromptTab label="Assistant" service="imbi-assistant" />
  ),
  availability: SettingsAvailability,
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
  memory: OrgMemoryPage,
  oauth: AuthProvidersManagement,
  'order-of-work': OrderOfWorkSettings,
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
  shortcuts: SettingsShortcuts,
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
  // With the sidebar, the Settings nav takes the place of the main nav.
  const side = useUiPreferences().prefs.nav === 'side'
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

  return (
    <div className="flex">
      {!side && (
        <SideNav>
          <SettingsNav />
        </SideNav>
      )}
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
          {/* PageCreateButton renders the page's create button here. */}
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
            <PageActionsSlot.Provider value={actions}>
              <Content key={`${current.id}:${orgSlug ?? ''}`} />
            </PageActionsSlot.Provider>
          </PromptOrgContext.Provider>
        )}
      </div>
    </div>
  )
}
