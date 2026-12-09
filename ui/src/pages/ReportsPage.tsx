import type * as React from 'react'
import { useEffect, useState } from 'react'

import { useNavigate, useParams } from 'react-router-dom'

import { AgentUsageReport } from '@/components/reports/AgentUsageReport'
import { DocumentReadershipReport } from '@/components/reports/DocumentReadershipReport'
import { MonthlyImprovementReport } from '@/components/reports/MonthlyImprovementReport'
import { OperationsLogReport } from '@/components/reports/OperationsLogReport'
import { PRActivityReport } from '@/components/reports/PRActivityReport'
import { ScoreHistoryReport } from '@/components/reports/ScoreHistoryReport'
import { SystemHealthReport } from '@/components/reports/SystemHealthReport'
import { TeamKPIReport } from '@/components/reports/TeamKPIReport'
import { SideNav, SideNavHeading, SideNavLink } from '@/components/SideNav'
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
      <SideNav
        filter={filter}
        label="Reports"
        noun="report"
        onFilter={setFilter}
      >
        {GROUPS.filter((g) => shown.some((e) => e.group === g)).map((group) => (
          <div className="pb-3" key={group}>
            <SideNavHeading>{group}</SideNavHeading>
            {shown
              .filter((e) => e.group === group)
              .map((e) => (
                <SideNavLink current={e.id === activeId} key={e.id} to={e.path}>
                  {e.label}
                </SideNavLink>
              ))}
          </div>
        ))}
      </SideNav>
      <div className="min-w-0 flex-1">
        <ZonePage entity={active.label} note={active.note}>
          <Body />
        </ZonePage>
      </div>
    </div>
  )
}
