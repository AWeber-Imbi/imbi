import { lazy, Suspense, useEffect } from 'react'

import { Navigate, Route, Routes, useLocation } from 'react-router-dom'

import { Toaster } from 'sonner'

import { redirectFor } from '@/lib/nav'
import { session } from '@/lib/storage'

import { ApiUnavailable } from './components/ApiUnavailable'
import { AppShell } from './components/AppShell'
import { BootstrapGate } from './components/BootstrapGate'
import { ErrorBoundary } from './components/ErrorBoundary'
import { RealtimeProvider } from './components/RealtimeProvider'
import { Sk } from './components/ui/skeleton'
import { OrganizationProvider } from './contexts/OrganizationContext'
import { ThemeProvider } from './contexts/ThemeContext'
import { useAuth } from './hooks/useAuth'
import { useVersionCheck } from './hooks/useVersionCheck'
import { LegacyTasksRedirect } from './pages/LegacyTasksRedirect'

const DashboardPage = lazy(() =>
  import('./pages/DashboardPage').then((m) => ({ default: m.DashboardPage })),
)
const DeploymentsPage = lazy(() =>
  import('./pages/DeploymentsPage').then((m) => ({
    default: m.DeploymentsPage,
  })),
)
const PackagesPage = lazy(() =>
  import('./pages/PackagesPage').then((m) => ({ default: m.PackagesPage })),
)
const ProjectsPage = lazy(() =>
  import('./pages/ProjectsPage').then((m) => ({ default: m.ProjectsPage })),
)
const ProjectDetailPage = lazy(() =>
  import('./pages/ProjectDetailPage').then((m) => ({
    default: m.ProjectDetailPage,
  })),
)
const DocumentsIndexPage = lazy(() =>
  import('./pages/DocumentsIndexPage').then((m) => ({
    default: m.DocumentsIndexPage,
  })),
)
const AssistantPage = lazy(() =>
  import('./pages/AssistantPage').then((m) => ({ default: m.AssistantPage })),
)
const AgentsPage = lazy(() =>
  import('./pages/AgentsPage').then((m) => ({ default: m.AgentsPage })),
)
const TicketsPage = lazy(() =>
  import('./pages/TicketsPage').then((m) => ({ default: m.TicketsPage })),
)
const InitiativesPage = lazy(() =>
  import('./pages/InitiativesPage').then((m) => ({
    default: m.InitiativesPage,
  })),
)
const InitiativePage = lazy(() =>
  import('./pages/InitiativePage').then((m) => ({
    default: m.InitiativePage,
  })),
)
const LogsPage = lazy(() =>
  import('./pages/LogsPage').then((m) => ({ default: m.LogsPage })),
)
const PullRequestsPage = lazy(() =>
  import('./pages/PullRequestsPage').then((m) => ({
    default: m.PullRequestsPage,
  })),
)
const PromptsPage = lazy(() =>
  import('./pages/PromptsPage').then((m) => ({ default: m.PromptsPage })),
)
const ReportsPage = lazy(() =>
  import('./pages/ReportsPage').then((m) => ({ default: m.ReportsPage })),
)
const SchedulesPage = lazy(() =>
  import('./pages/SchedulesPage').then((m) => ({ default: m.SchedulesPage })),
)
const SettingsPage = lazy(() =>
  import('./pages/SettingsPage').then((m) => ({ default: m.SettingsPage })),
)
const TeamPage = lazy(() =>
  import('./pages/TeamPage').then((m) => ({ default: m.TeamPage })),
)
const TeamsPage = lazy(() =>
  import('./pages/TeamsPage').then((m) => ({ default: m.TeamsPage })),
)
const UserProfilePage = lazy(() =>
  import('./pages/UserProfile/UserProfilePage').then((m) => ({
    default: m.UserProfilePage,
  })),
)
const ErrorsPage = lazy(() =>
  import('./pages/ErrorsPage').then((m) => ({ default: m.ErrorsPage })),
)
const GraphPage = lazy(() =>
  import('./pages/GraphPage').then((m) => ({ default: m.GraphPage })),
)
const LoginPage = lazy(() =>
  import('./pages/LoginPage').then((m) => ({ default: m.LoginPage })),
)
const ResetPasswordPage = lazy(() =>
  import('./pages/ResetPasswordPage').then((m) => ({
    default: m.ResetPasswordPage,
  })),
)
const OAuthCallbackPage = lazy(() =>
  import('./pages/OAuthCallbackPage').then((m) => ({
    default: m.OAuthCallbackPage,
  })),
)

function App() {
  useVersionCheck()
  return (
    <ThemeProvider>
      <Toaster position="top-right" richColors />
      <ApiUnavailable />
      <RealtimeProvider />
      <OrganizationProvider>
        <ErrorBoundary>
          <Suspense fallback={<PageFallback />}>
            <BootstrapGate fallback={<PageFallback />}>
              <OldPathRedirect>
                <Routes>
                  <Route element={<LoginPage />} path="/login" />
                  <Route
                    element={<ResetPasswordPage />}
                    path="/reset-password"
                  />
                  <Route
                    element={<OAuthCallbackPage />}
                    path="/auth/callback"
                  />

                  <Route
                    element={
                      <ProtectedRoute>
                        <AppShell fallback={<PageBodyFallback />} />
                      </ProtectedRoute>
                    }
                  >
                    <Route
                      element={<DashboardPage />}
                      path="/dashboard/:tab?"
                    />
                    <Route
                      element={<DeploymentsPage />}
                      path="/deployments/:tab?"
                    />
                    <Route element={<ProjectsPage />} path="/projects" />
                    <Route element={<ProjectDetailPage />} path="/projects/*" />
                    <Route
                      element={<DocumentsIndexPage />}
                      path="/documents/:subId?/:subAction?"
                    />
                    <Route element={<ErrorsPage />} path="/errors" />
                    <Route element={<GraphPage />} path="/graph/:tab?" />
                    <Route element={<InitiativesPage />} path="/initiatives" />
                    <Route
                      element={<InitiativePage />}
                      path="/initiatives/:key/:tab?/:subId?/:subAction?"
                    />
                    <Route element={<LogsPage />} path="/logs" />
                    <Route element={<PackagesPage />} path="/packages/:tab?" />
                    <Route element={<PromptsPage />} path="/prompts" />
                    <Route
                      element={<PullRequestsPage />}
                      path="/pull-requests"
                    />
                    <Route
                      element={<ReportsPage />}
                      path="/reports/:reportId?"
                    />
                    <Route
                      element={<SchedulesPage />}
                      path="/schedules/:slug?/:action?"
                    />
                    <Route
                      element={<SettingsPage />}
                      path="/settings/:scope?/:section?/:slug?/:action?/:tab?/:item?"
                    />
                    <Route
                      element={<TicketsPage />}
                      path="/tickets/:slug?/:action?/:tab?"
                    />
                    {/* Tickets were Agents > Tasks before ADR 0028. Old
                    bookmarks and links use these URLs. */}
                    <Route
                      element={<LegacyTasksRedirect />}
                      path="/agents/tasks/:slug?/:action?/:tab?"
                    />
                    <Route
                      element={<AgentsPage />}
                      path="/agents/:section?/:slug?/:action?/:tab?/:item?"
                    />
                    <Route
                      element={<AssistantPage />}
                      path="/assistant/:conversationId?"
                    />
                    <Route element={<TeamsPage />} path="/teams" />
                    <Route element={<TeamPage />} path="/teams/:slug/:tab?" />
                    <Route
                      element={<UserProfilePage />}
                      path="/users/:email/:tab?/:subId?/:subAction?"
                    />
                  </Route>
                  <Route
                    element={<Navigate replace to="/dashboard" />}
                    path="/"
                  />
                  <Route
                    element={<Navigate replace to="/dashboard" />}
                    path="*"
                  />
                </Routes>
              </OldPathRedirect>
            </BootstrapGate>
          </Suspense>
        </ErrorBoundary>
      </OrganizationProvider>
    </ThemeProvider>
  )
}

// A page that moved: its old URL opens the new one, with the same query
// and hash. The old prefixes are in REDIRECTS of the nav registry.
function OldPathRedirect({ children }: { children: React.ReactNode }) {
  const { hash, pathname, search } = useLocation()
  const to = redirectFor(pathname)
  if (to) return <Navigate replace to={{ hash, pathname: to, search }} />
  return <>{children}</>
}

// The content footprint of PageFallback, without the top bar. The shell
// shows it under the real bar while a page chunk loads.
function PageBodyFallback() {
  return (
    <main className="mx-auto max-w-[1400px] px-6 pt-8">
      <Sk h={28} r={6} w={220} />
      <div className="mt-6 grid grid-cols-1 gap-4 md:grid-cols-3">
        {Array.from({ length: 3 }).map((_, i) => (
          <Sk h={96} key={i} r={12} />
        ))}
      </div>
      <div className="mt-6 space-y-3">
        {Array.from({ length: 6 }).map((_, i) => (
          <Sk h={56} key={i} r={8} />
        ))}
      </div>
    </main>
  )
}

// App-shell skeleton shown while a lazy route chunk loads, during the
// bootstrap gate, and during auth resolution. Mirrors the fixed top nav
// (<Navigation />) plus a generic content footprint so the chrome reads as
// present before the page module arrives — never a centered "Loading…".
function PageFallback() {
  return (
    <div aria-busy className="bg-tertiary text-primary min-h-screen">
      <div className="border-tertiary bg-primary fixed top-0 right-0 left-0 z-50 border-b">
        <div className="flex h-16 items-center justify-between px-6">
          <div className="flex items-center gap-8">
            <div className="flex items-center gap-2">
              <Sk circle h={32} w={32} />
              <Sk h={14} r={4} w={64} />
            </div>
            <div className="hidden items-center gap-6 md:flex">
              {[56, 64, 72, 60].map((w, i) => (
                <Sk h={14} key={i} r={4} w={w} />
              ))}
            </div>
          </div>
          <div className="flex items-center gap-3">
            <Sk h={32} r={8} w={140} />
            <Sk circle h={32} w={32} />
          </div>
        </div>
      </div>
      <PageBodyFallback />
    </div>
  )
}

function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const { isAuthenticated, isLoading } = useAuth()

  useEffect(() => {
    if (!isAuthenticated && !isLoading) savePostLoginRedirect()
  }, [isAuthenticated, isLoading])

  if (isLoading) {
    return <PageFallback />
  }

  if (!isAuthenticated) {
    return <Navigate replace to="/login" />
  }

  return <>{children}</>
}

function savePostLoginRedirect() {
  const { pathname, search } = window.location
  if (pathname === '/login' || pathname === '/auth/callback') return
  session.setItem('imbi_redirect_after_login', pathname + search)
}

export default App
