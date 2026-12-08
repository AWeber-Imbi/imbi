import { ProjectsView } from '@/components/ProjectsView'
import { usePageTitle } from '@/hooks/usePageTitle'

export function ProjectsPage() {
  usePageTitle('Projects')
  return (
    <main className="pt-16">
      <ProjectsView />
    </main>
  )
}
