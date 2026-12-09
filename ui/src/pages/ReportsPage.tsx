import type * as React from 'react'
import { useEffect, useState } from 'react'

import { Link, useNavigate, useParams } from 'react-router-dom'

import { AgentUsageReport } from '@/components/reports/AgentUsageReport'
import { DocumentReadershipReport } from '@/components/reports/DocumentReadershipReport'
import { MonthlyImprovementReport } from '@/components/reports/MonthlyImprovementReport'
import { OperationsLogReport } from '@/components/reports/OperationsLogReport'
import { PRActivityReport } from '@/components/reports/PRActivityReport'
import { ScoreHistoryReport } from '@/components/reports/ScoreHistoryReport'
import { SystemHealthReport } from '@/components/reports/SystemHealthReport'
import { TeamKPIReport } from '@/components/reports/TeamKPIReport'
import { Input } from '@/components/ui/input'
import { ZonePage } from '@/components/ZonePage'
import { useNavAccess } from '@/hooks/useNavAccess'
import { canSee, type ReportEntry, REPORTS } from '@/lib/nav'

// The body of each report of the nav registry, by report id.
const BODIES: Record<string, React.ComponentType> = {
  'agent-usage': AgentUsageReport,
  'document-readership': DocumentReadershipReport,
  'monthly-improvement': MonthlyImprovementReport,
  'operations-log': OperationsLogReport,
  'pr-activity': PRActivityReport,
  'score-history': ScoreHistoryReport,
  'system-health': SystemHealthReport,
  'team-kpi': TeamKPIReport,
}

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
  const listed = REPORTS.filter((e) => canSee(e.gate, access))

  const activeId =
    reportId && listed.some((e) => e.id === reportId)
      ? reportId
      : DEFAULT_REPORT
  const active = REPORTS.find((r) => r.id === activeId) ?? REPORTS[0]
  const Body = BODIES[active.id]
  const text = filter.trim().toLowerCase()
  const shown = listed.filter((e) => e.label.toLowerCase().includes(text))

  // Canonicalize bare /reports (and unknown ids) to an explicit report URL
  useEffect(() => {
    if (reportId !== activeId) {
      navigate(`/reports/${activeId}`, { replace: true })
    }
  }, [reportId, activeId, navigate])

  return (
    <div className="flex">
      <aside className="border-tertiary bg-primary sticky top-(--app-top) mt-(--app-top) h-[calc(100vh-var(--app-top))] w-64 shrink-0 overflow-y-auto border-r px-3 py-4">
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
      <div className="min-w-0 flex-1">
        <ZonePage entity={active.label} note={active.note}>
          <Body />
        </ZonePage>
      </div>
    </div>
  )
}
