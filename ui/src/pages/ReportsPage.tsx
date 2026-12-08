import type * as React from 'react'
import { useEffect } from 'react'

import { Link, useNavigate, useParams } from 'react-router-dom'

import type { LucideIcon } from 'lucide-react'
import {
  Activity,
  BarChart3,
  BookOpen,
  Bot,
  GitCommitHorizontal,
  HeartPulse,
  TrendingUp,
} from 'lucide-react'

import { AgentUsageReport } from '@/components/reports/AgentUsageReport'
import { DocumentReadershipReport } from '@/components/reports/DocumentReadershipReport'
import { MonthlyImprovementReport } from '@/components/reports/MonthlyImprovementReport'
import { OperationsLogReport } from '@/components/reports/OperationsLogReport'
import { PRActivityReport } from '@/components/reports/PRActivityReport'
import { ScoreHistoryReport } from '@/components/reports/ScoreHistoryReport'
import { SystemHealthReport } from '@/components/reports/SystemHealthReport'
import { TeamKPIReport } from '@/components/reports/TeamKPIReport'
import { useNavAccess } from '@/hooks/useNavAccess'
import { usePageTitle } from '@/hooks/usePageTitle'
import { canSee, REPORTS as LISTED, type ReportEntry } from '@/lib/nav'

interface Report {
  // Owned by the report definition so adding a report is a single entry
  // here -- sidebar link and rendered body both come off of this row,
  // rather than an entry plus a branch in a render chain.
  component: React.ComponentType
  description: string
  icon: LucideIcon
  id: string
  label: string
  subtitle: string
}

// The body of each report. The sidebar lists them in the groups of the
// nav registry.
const REPORTS: Report[] = [
  {
    component: OperationsLogReport,
    description: 'Deployments, changes, and incidents',
    icon: Activity,
    id: 'operations-log',
    label: 'Operations Log',
    subtitle: 'Operational events across the org',
  },
  {
    component: MonthlyImprovementReport,
    description: 'Month-over-month score delta',
    icon: TrendingUp,
    id: 'monthly-improvement',
    label: 'Monthly Improvement',
    subtitle: 'Score improvement by team for a selected month',
  },
  {
    component: PRActivityReport,
    description: 'PR outcomes per member',
    icon: Activity,
    id: 'pr-activity',
    label: 'PR Activity',
    subtitle:
      'PRs created, open, closed, and merged per team member, since a chosen date',
  },
  {
    component: ScoreHistoryReport,
    description: 'Score trends over time per team',
    icon: GitCommitHorizontal,
    id: 'score-history',
    label: 'Score History',
    subtitle: 'Avg score trend per team over time',
  },
  {
    component: DocumentReadershipReport,
    description: 'Which documents get read, and which do not',
    icon: BookOpen,
    id: 'document-readership',
    label: 'Document Readership',
    subtitle: 'Most-read, stale, and never-read documents across the org',
  },
  {
    component: TeamKPIReport,
    description: 'Avg quality score per team',
    icon: BarChart3,
    id: 'team-kpi',
    label: 'Team KPI',
    subtitle: 'Quality score rollup by team',
  },
  {
    component: AgentUsageReport,
    description: 'Agent tokens and spend',
    icon: Bot,
    id: 'agent-usage',
    label: 'Agent Usage',
    subtitle: 'Token use and cost of the agents, by day and by agent',
  },
  {
    component: SystemHealthReport,
    description: 'Datastores, services and Iggy topics',
    icon: HeartPulse,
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

// fallow-ignore-next-line complexity
export function ReportsPage() {
  usePageTitle('Reports')
  const { reportId } = useParams<{ reportId?: string }>()
  const navigate = useNavigate()
  const access = useNavAccess()
  // A report the user may not open counts as unknown.
  const listed = LISTED.filter((e) => canSee(e.gate, access))

  const activeId =
    reportId && listed.some((e) => e.id === reportId)
      ? reportId
      : DEFAULT_REPORT
  const active = REPORTS.find((r) => r.id === activeId) ?? REPORTS[0]

  // Canonicalize bare /reports (and unknown ids) to an explicit report URL
  useEffect(() => {
    if (reportId !== activeId) {
      navigate(`/reports/${activeId}`, { replace: true })
    }
  }, [reportId, activeId, navigate])

  return (
    <main className="pt-(--app-top)">
      <div className="mx-auto flex max-w-screen-2xl gap-6 px-6 py-7">
        {/* Left sidebar — report list */}
        <aside className="w-56 shrink-0">
          <div className="border-tertiary bg-primary rounded-lg border">
            <div className="border-tertiary border-b px-4 py-3">
              <div className="text-overline text-tertiary tracking-wide uppercase">
                Reports
              </div>
            </div>
            {GROUPS.filter((g) => listed.some((e) => e.group === g)).map(
              (group) => (
                <div className="space-y-1 p-2" key={group}>
                  <div className="text-tertiary px-4 py-1 text-xs font-medium">
                    {group}
                  </div>
                  {listed
                    .filter((e) => e.group === group)
                    .map((e) => {
                      const r = REPORTS.find((b) => b.id === e.id)
                      return (
                        r && (
                          <ReportLink
                            active={r.id === activeId}
                            key={r.id}
                            report={r}
                          />
                        )
                      )
                    })}
                </div>
              ),
            )}
          </div>
        </aside>

        {/* Main content */}
        <div className="min-w-0 flex-1">
          <div className="mb-5 flex items-baseline gap-3">
            <h1 className="text-primary text-[18px] font-medium">
              {active.label}
            </h1>
            <span className="text-tertiary text-sm">{active.subtitle}</span>
          </div>
          <active.component />
        </div>
      </div>
    </main>
  )
}

function ReportLink({
  active,
  report: r,
}: {
  active: boolean
  report: Report
}) {
  return (
    <Link
      className={`flex w-full items-start gap-3 rounded-lg px-4 py-3 text-left transition-colors ${
        active
          ? 'bg-warning text-warning'
          : 'text-secondary hover:bg-secondary hover:text-primary'
      }`}
      to={`/reports/${r.id}`}
    >
      <r.icon className="mt-0.5 size-3.5 shrink-0" />
      <div>
        <div className="text-[13px] font-medium">{r.label}</div>
        <div className="mt-0.5 text-[11px] opacity-70">{r.description}</div>
      </div>
    </Link>
  )
}
