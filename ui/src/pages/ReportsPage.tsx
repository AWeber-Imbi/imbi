import type * as React from 'react'
import { useEffect } from 'react'

import { useLocation, useNavigate, useParams } from 'react-router-dom'

import { AgentUsageReport } from '@/components/reports/AgentUsageReport'
import { DocumentReadershipReport } from '@/components/reports/DocumentReadershipReport'
import { MonthlyImprovementReport } from '@/components/reports/MonthlyImprovementReport'
import { OperationsLogReport } from '@/components/reports/OperationsLogReport'
import { PRActivityReport } from '@/components/reports/PRActivityReport'
import { ScoreHistoryReport } from '@/components/reports/ScoreHistoryReport'
import { SystemHealthReport } from '@/components/reports/SystemHealthReport'
import { TeamKPIReport } from '@/components/reports/TeamKPIReport'
import { ZonePage } from '@/components/ZonePage'
import { useNavAccess } from '@/hooks/useNavAccess'
import { canSee, REPORTS } from '@/lib/nav'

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

const DEFAULT_REPORT = 'monthly-improvement'

export function ReportsPage() {
  const { reportId } = useParams<{ reportId?: string }>()
  const navigate = useNavigate()
  const { search } = useLocation()
  const access = useNavAccess()
  // A report the user may not open counts as unknown.
  const listed = REPORTS.filter((e) => canSee(e.gate, access))

  const activeId =
    reportId && listed.some((e) => e.id === reportId)
      ? reportId
      : DEFAULT_REPORT
  const active = REPORTS.find((r) => r.id === activeId) ?? REPORTS[0]
  const Body = BODIES[active.id]

  // Canonicalize bare /reports (and unknown ids) to an explicit report URL
  useEffect(() => {
    if (reportId !== activeId) {
      navigate({ pathname: `/reports/${activeId}`, search }, { replace: true })
    }
  }, [reportId, activeId, navigate, search])

  // Each report is a page of the Reports zone menu: ZonePage takes the
  // title and note from the nav registry.
  return (
    <ZonePage>
      <Body />
    </ZonePage>
  )
}
