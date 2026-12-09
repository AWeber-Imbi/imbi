import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'

import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { ReportsPage } from '../ReportsPage'

// The report bodies are not under test.
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/reports/MonthlyImprovementReport', () => ({
  MonthlyImprovementReport: () => <p>Monthly body</p>,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/reports/SystemHealthReport', () => ({
  SystemHealthReport: () => <p>System health body</p>,
}))

const auth = vi.hoisted(() => ({ isAdmin: false }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({
    can: () => true,
    hasLogSources: false,
    isAdmin: auth.isAdmin,
  }),
}))

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          element={
            <>
              <ReportsPage />
              <Where />
            </>
          }
          path="/reports/:reportId?"
        />
      </Routes>
    </MemoryRouter>,
  )
}

function Where() {
  return <span data-testid="path">{useLocation().pathname}</span>
}

describe('System Health report', () => {
  it('is listed and opens for an admin', () => {
    auth.isAdmin = true
    renderAt('/reports/system-health')
    expect(screen.getByText('System health body')).toBeInTheDocument()
    expect(
      screen.getByRole('heading', { level: 1, name: 'System Health' }),
    ).toBeInTheDocument()
  })

  it('is not listed for a non-admin, and its URL opens the default', () => {
    auth.isAdmin = false
    renderAt('/reports/system-health')
    expect(screen.queryByText('System health body')).not.toBeInTheDocument()
    expect(screen.getByTestId('path')).toHaveTextContent(
      '/reports/monthly-improvement',
    )
  })
})

describe('Reports shell', () => {
  it('shows the breadcrumb and the report header', () => {
    renderAt('/reports/monthly-improvement')
    const crumb = screen.getByRole('navigation', { name: 'Breadcrumb' })
    expect(crumb).toHaveTextContent('Reports›Monthly Improvement')
    expect(
      screen.getByRole('heading', { level: 1, name: 'Monthly Improvement' }),
    ).toBeInTheDocument()
    // The Reports zone menu lists the reports; the page has no sidebar.
    expect(
      screen.queryByRole('navigation', { name: 'Reports' }),
    ).not.toBeInTheDocument()
  })
})
