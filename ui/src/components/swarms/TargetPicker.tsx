import { ProjectPicker } from '@/components/agents/ProjectPicker'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { useProjectTypes } from '@/hooks/useOrgResources'

/** The projects of a target: a project type, or a list of projects. A
 * swarm run and an initiative (PRD K1) use it. */
export function TargetPicker({
  disabled,
  id,
  kind,
  onProjectIds,
  onProjectType,
  orgSlug,
  projectIds,
  projectType,
}: {
  disabled?: boolean
  id: string
  kind: 'projects' | 'type'
  onProjectIds: (ids: string[]) => void
  onProjectType: (slug: string) => void
  orgSlug: string
  projectIds: string[]
  projectType: string
}) {
  const { data: types = [] } = useProjectTypes(orgSlug)
  if (kind === 'projects')
    return (
      <ProjectPicker
        disabled={disabled}
        id={id}
        isOpen
        onChange={onProjectIds}
        orgSlug={orgSlug}
        value={projectIds}
      />
    )
  return (
    <Select
      disabled={disabled}
      onValueChange={onProjectType}
      value={projectType}
    >
      <SelectTrigger aria-label="Project type" id={id}>
        <SelectValue placeholder="Select a project type" />
      </SelectTrigger>
      <SelectContent>
        {types.map((t) => (
          <SelectItem key={t.slug} value={t.slug}>
            {t.name}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
