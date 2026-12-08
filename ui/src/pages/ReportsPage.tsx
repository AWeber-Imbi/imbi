import type * as React from 'react'
import { useEffect, useState } from 'react'

import { Link, useNavigate, useParams } from 'react-router-dom'

import { Breadcrumb } from '@/components/Breadcrumb'
import { AgentUsageReport } from '@/components/reports/AgentUsageReport'
import { DocumentReadershipReport } from '@/components/reports/DocumentReadershipReport'
import { MonthlyImprovementReport } from '@/components/reports/MonthlyImprovementReport'
import { OperationsLogReport } from '@/components/reports/OperationsLogReport'
import { PRActivityReport } from '@/components/reports/PRActivityReport'
import { ScoreHistoryReport } from '@/components/reports/ScoreHistoryReport'
import { SystemHealthReport } from '@/components/reports/SystemHealthReport'
import { TeamKPIReport } from '@/components/reports/TeamKPIReport'
import { Input } from '@/components/ui/input'
import { useNavAccess } from '@/hooks/useNavAccess'
import { usePageTitle } from '@/hooks/usePageTitle'
import { canSee, REPORTS as LISTED, type ReportEntry } from '@/lib/nav'

interface Report {
  // Owned by the report definition so adding a report is a single entry
  // here -- sidebar link and rendered body both come off of this row,
  // rather than an entry plus a branch in a render chain.
  component: React.ComponentType
  id: string
  label: string
  subtitle: string
}

// The body of each report. The sidebar lists them in the groups of the
// nav registry.
const REPORTS: Report[] = [
  {
    component: OperationsLogReport,
    id: 'operations-log',
    label: 'Operations Log',
    subtitle: 'Operational events across the org',
  },
  {
    component: MonthlyImprovementReport,
    id: 'monthly-improvement',
    label: 'Monthly Improvement',
    subtitle: 'Score improvement by team for a selected month',
  },
  {
    component: PRActivityReport,
    id: 'pr-activity',
    label: 'PR Activity',
    subtitle:
      'PRs created, open, closed, and merged per team member, since a chosen date',
  },
  {
    component: ScoreHistoryReport,
    id: 'score-history',
    label: 'Score History',
    subtitle: 'Avg score trend per team over time',
  },
  {
    component: DocumentReadershipReport,
    id: 'document-readership',
    label: 'Document Readership',
    subtitle: 'Most-read, stale, and never-read documents across the org',
  },
  {
    component: TeamKPIReport,
    id: 'team-kpi',
    label: 'Team KPI',
    subtitle: 'Quality score rollup by team',
  },
  {
    component: AgentUsageReport,
    id: 'agent-usage',
    label: 'Agent Usage',
    subtitle: 'Token use and cost of the agents, by day and by agent',
  },
  {
    component: SystemHealthReport,
    id: 'system-health',
    label: 'System Health',
    subtitle: 'The state of the datastores and services of this Imbi',
  },
]

const GROUPS: ReportEntry['group'][] = [
  'Quality',
  'Delivery',
  'Usage',
  'Platform',
]

const DEFAULT_REPORT = 'monthly-improvement'

export function ReportsPage() {
  const { reportId } = useParams<{ reportId?: string }>()
  const navigate = useNavigate()
  const access = useNavAccess()
  const [filter, setFilter] = useState('')
  // A report the user may not open counts as unknown.
  const listed = LISTED.filter((e) => canSee(e.gate, access))

  const activeId =
    reportId && listed.some((e) => e.id === reportId)
      ? reportId
      : DEFAULT_REPORT
  const active = REPORTS.find((r) => r.id === activeId) ?? REPORTS[0]
  usePageTitle(active.label)
  const text = filter.trim().toLowerCase()
  const shown = listed.filter((e) => e.label.toLowerCase().includes(text))

  // Canonicalize bare /reports (and unknown ids) to an explicit report URL
  useEffect(() => {
    if (reportId !== activeId) {
      navigate(`/reports/${activeId}`, { replace: true })
    }
  }, [reportId, activeId, navigate])

  return (
    <main className="flex pt-(--app-top)">
      <aside className="border-tertiary bg-primary sticky top-(--app-top) h-[calc(100vh-var(--app-top))] w-64 shrink-0 overflow-y-auto border-r px-3 py-4">
        <Input
          aria-label="Find a report"
          className="mb-3 h-8 text-sm"
          onChange={(e) => setFilter(e.target.value)}
          placeholder="Find a report"
          value={filter}
        />
        <nav aria-label="Reports">
          {GROUPS.filter((g) => shown.some((e) => e.group === g)).map(
            (group) => (
              <div className="pb-3" key={group}>
                <h2 className="text-tertiary px-2 pt-2 pb-1 text-[11px] font-semibold tracking-wider uppercase">
                  {group}
                </h2>
                {shown
                  .filter((e) => e.group === group)
                  .map((e) => (
                    <Link
                      aria-current={e.id === activeId ? 'page' : undefined}
                      className={`block rounded-md px-2 py-1.5 text-sm ${
                        e.id === activeId
                          ? 'bg-amber-bg text-amber-text font-medium'
                          : 'text-secondary hover:bg-secondary hover:text-primary'
                      }`}
                      key={e.id}
                      to={`/reports/${e.id}`}
                    >
                      {e.label}
                    </Link>
                  ))}
              </div>
            ),
          )}
        </nav>
      </aside>
      <div className="min-w-0 flex-1 p-8">
        <Breadcrumb entity={active.label} />
        <div className="mb-5 flex items-baseline gap-3">
          <h1 className="text-primary text-2xl font-semibold">
            {active.label}
          </h1>
          <span className="text-tertiary text-sm">{active.subtitle}</span>
        </div>
        <active.component />
      </div>
    </main>
  )
}
