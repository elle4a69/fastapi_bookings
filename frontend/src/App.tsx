import { Suspense, lazy } from "react"
import { BrowserRouter, Navigate, Outlet, Route, Routes, useLocation } from "react-router-dom"

import { navigation } from "@/components/navigation"
import { AdminLayout } from "@/layouts/admin-layout"
import { getActiveTenantFromHost, getAdminAccessToken } from "@/lib/api"
import { Toaster } from "@/components/ui/sonner"

// Lazy loaded page components
const CategoriesPage = lazy(() => import("@/pages/admin/catalog/categories"))
const LocationsPage = lazy(() => import("@/pages/admin/catalog/locations"))
const ServicesPage = lazy(() => import("@/pages/admin/catalog/services"))
const ProvidersPage = lazy(() => import("@/pages/admin/catalog/providers"))
const SchedulingPage = lazy(() => import("@/pages/admin/catalog/scheduling"))
const ClientsPage = lazy(() => import("@/pages/admin/clients"))

const DashboardPage = lazy(() => import("@/pages/admin/dashboard"))
const WorkdaysPage = lazy(() => import("@/pages/admin/schedule/workdays"))
const ExceptionsPage = lazy(() => import("@/pages/admin/schedule/exceptions"))
const BookingsPage = lazy(() => import("@/pages/admin/bookings"))
const DailyTallyPage = lazy(() => import("@/pages/admin/daily-tally"))
const CalendarPage = lazy(() => import("@/pages/admin/calendar"))
const BookingFormsPage = lazy(() => import("@/pages/admin/booking-forms"))
const BookingFormEditorPage = lazy(() => import("@/pages/admin/booking-form-editor"))

const AddOnsPage = lazy(() => import("@/pages/admin/catalog/add-ons"))
const ProductsPage = lazy(() => import("@/pages/admin/catalog/products"))
const PackagesPage = lazy(() => import("@/pages/admin/catalog/packages"))
const ResourcesPage = lazy(() => import("@/pages/admin/resources"))
const RelationshipsPage = lazy(() => import("@/pages/admin/relationships"))
const RelationshipsMatrixPage = lazy(() => import("@/pages/admin/relationships-matrix"))
const RelationshipsTreePage = lazy(() => import("@/pages/admin/relationships-tree"))

const TaxRatesPage = lazy(() => import("@/pages/admin/finance/tax-rates"))
const ProcessorsPage = lazy(() => import("@/pages/admin/finance/processors"))
const InvoicesPage = lazy(() => import("@/pages/admin/finance/invoices").then(m => ({ default: m.InvoicesPage })))
const PaymentsPage = lazy(() => import("@/pages/admin/finance/payments").then(m => ({ default: m.PaymentsPage })))
const PromotionsPage = lazy(() => import("@/pages/admin/finance/promotions").then(m => ({ default: m.PromotionsPage })))
const ReviewsPage = lazy(() => import("@/pages/admin/reviews"))
const AdditionalFieldsPage = lazy(() => import("@/pages/admin/configuration/additional-fields"))
const MediaPage = lazy(() => import("@/pages/admin/media"))
const SmsAssistantPage = lazy(() => import("@/pages/admin/sms-assistant"))

const AssistantStudioPage = lazy(() => import("@/pages/admin/assistant-studio"))
const BusinessAssistantPage = lazy(() => import("@/pages/admin/business-assistant"))

const MessagesPage = lazy(() => import("@/pages/admin/notifications/messages"))
const TemplatesPage = lazy(() => import("@/pages/admin/notifications/templates"))
const RemindersPage = lazy(() => import("@/pages/admin/notifications/reminders"))
const BusinessSettings = lazy(() => import("@/pages/admin/settings/business"))
const TenantModulesPage = lazy(() => import("@/pages/admin/settings/modules"))
const PlanBillingPage = lazy(() => import("@/pages/admin/plan-billing"))
const PlatformBillingConsolePage = lazy(() => import("@/pages/admin/platform-billing-console"))
const TenantsPage = lazy(() => import("@/pages/admin/tenants"))
const WebhooksSettings = lazy(() => import("@/pages/admin/settings/webhooks"))
const PluginsSettings = lazy(() => import("@/pages/admin/settings/plugins"))
const GDPRPage = lazy(() => import("@/pages/admin/compliance/gdpr"))
const AuditLogsPage = lazy(() => import("@/pages/admin/audit"))
const SystemPage = lazy(() => import("@/pages/admin/system"))
const TelemetryPage = lazy(() => import("@/pages/admin/telemetry"))
const SimulationHarnessPage = lazy(() => import("@/pages/admin/simulation-harness"))
const CodingCockpitPage = lazy(() => import("@/pages/admin/coding-cockpit"))
const CodexSupervisorPage = lazy(() => import("@/pages/admin/codex-supervisor"))
const PublicBookingPage = lazy(() => import("@/pages/public/booking-page"))
const PublicUploadPage = lazy(() => import("@/pages/public/upload-page"))
const ArrivalPage = lazy(() => import("@/pages/public/arrival-page"))
const WebsiteBuilderPage = lazy(() => import("@/pages/admin/website"))
const PublicWebsitePage = lazy(() => import("@/pages/public/website-page"))
const UmbrellaDirectoryPage = lazy(() => import("@/pages/directory/umbrella-directory-page"))
const LoginPage = lazy(() => import("@/pages/login"))
const SignupPage = lazy(() => import("@/pages/public/signup-page"))

// Provider self-service portal pages
const MySchedulePage = lazy(() => import("@/pages/admin/provider/my-schedule"))
const MyJobsPage = lazy(() => import("@/pages/admin/provider/my-jobs"))
const MyProfilePage = lazy(() => import("@/pages/admin/provider/my-profile"))

// Client self-service portal & dispute center pages
const PortalLoginPage = lazy(() => import("@/pages/portal/portal-login"))
const PortalDashboardPage = lazy(() => import("@/pages/portal/portal-dashboard"))

import { AuthProvider, useAuth } from "@/context/auth-context"
import { ClientPortalProvider } from "@/context/client-portal-context"
import { TranslationProvider } from "@/context/TranslationContext"


const adminRoutes = navigation.flatMap((section) =>
  section.items.flatMap((item) => {
    if (item.url) {
      return [{ path: item.url, title: item.title }]
    }

    return (item.children ?? []).map((child) => ({
      path: child.url,
      title: child.title,
    }))
  }),
)

function RoutePlaceholder({ title }: { title: string }) {
  const { pathname } = useLocation()

  return (
    <section className="mx-auto flex w-full max-w-7xl flex-col gap-4">
      <div className="flex flex-col gap-1">
        <p className="text-sm font-medium text-primary">Admin workspace</p>
        <h1 className="text-2xl font-semibold tracking-tight sm:text-3xl">{title}</h1>
        <p className="text-sm text-muted-foreground">The application shell is ready for this module.</p>
      </div>
      <div className="rounded-xl border bg-card p-5 shadow-sm">
        <p className="text-sm text-muted-foreground">
          Current route: <code className="rounded bg-muted px-1.5 py-0.5 text-foreground">{pathname}</code>
        </p>
      </div>
    </section>
  )
}

function ErrorPage({ code, title }: { code: string; title: string }) {
  return (
    <main className="grid min-h-svh place-items-center p-6">
      <section className="flex max-w-md flex-col gap-3 text-center">
        <p className="text-sm font-semibold text-primary">{code}</p>
        <h1 className="text-3xl font-semibold tracking-tight">{title}</h1>
        <a className="text-sm font-medium text-primary underline-offset-4 hover:underline" href="/admin">
          Return to the admin workspace
        </a>
      </section>
    </main>
  )
}

function PageLoader() {
  return (
    <div className="flex h-48 w-full items-center justify-center text-sm text-muted-foreground">
      <div className="flex items-center gap-2">
        <div className="h-4 w-4 animate-spin rounded-full border-2 border-primary border-t-transparent" />
        <span>Loading page...</span>
      </div>
    </div>
  )
}

function RequireAdminSession() {
  const location = useLocation()
  const { user, isLoading } = useAuth()

  if (isLoading) {
    return <PageLoader />
  }

  if (!user && !getAdminAccessToken()) {
    return <Navigate to="/login" replace state={{ from: { pathname: location.pathname } }} />
  }

  return <Outlet />
}

function AdminDashboardOrSchedule() {
  const { isProvider } = useAuth()
  if (isProvider) {
    return <Navigate to="/admin/my-schedule" replace />
  }
  return <DashboardPage />
}

function RootRoute() {
  if (getActiveTenantFromHost()) {
    return <PublicWebsitePage />
  }
  return <Navigate to="/admin" replace />
}

function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <TranslationProvider>
          <Suspense fallback={<PageLoader />}>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route element={<RequireAdminSession />}>
              <Route element={<AdminLayout />}>
                <Route path="/admin" element={<AdminDashboardOrSchedule />} />
                <Route path="/admin/dashboard" element={<AdminDashboardOrSchedule />} />
                <Route path="/admin/my-schedule" element={<MySchedulePage />} />
                <Route path="/admin/my-jobs" element={<MyJobsPage />} />
                <Route path="/admin/my-profile" element={<MyProfilePage />} />
                {adminRoutes.map((route) => (
                  <Route
                    key={route.path}
                    path={route.path}
                    element={
                      route.path === '/admin' ? <AdminDashboardOrSchedule /> :
                      route.path === '/admin/dashboard' ? <AdminDashboardOrSchedule /> :
                      route.path === '/admin/catalog/categories' ? <CategoriesPage /> :
                      route.path === '/admin/catalog/locations' ? <LocationsPage /> :
                      route.path === '/admin/catalog/services' ? <ServicesPage /> :
                      route.path === '/admin/catalog/providers' ? <ProvidersPage /> :
                      route.path === '/admin/catalog/scheduling' ? <SchedulingPage /> :
                      route.path === '/admin/schedule/exceptions' ? <ExceptionsPage /> :
                      route.path === '/admin/clients' ? <ClientsPage /> :
                      route.path === '/admin/schedule/workdays' ? <WorkdaysPage /> :
                      route.path === '/admin/bookings' ? <BookingsPage /> :
                      route.path === '/admin/daily-tally' ? <DailyTallyPage /> :
                      route.path === '/admin/calendar' ? <CalendarPage /> :
                      route.path === '/admin/booking-forms' ? <BookingFormsPage /> :
                      route.path === '/admin/catalog/add-ons' ? <AddOnsPage /> :
                      route.path === '/admin/catalog/products' ? <ProductsPage /> :
                      route.path === '/admin/catalog/packages' ? <PackagesPage /> :
                      route.path === '/admin/resources' ? <ResourcesPage /> :
                      route.path === '/admin/relationships' ? <RelationshipsPage /> :
                      route.path === '/admin/relationships-matrix' ? <RelationshipsMatrixPage /> :
                      route.path === '/admin/relationships-tree' ? <RelationshipsTreePage /> :
                      route.path === '/admin/finance/tax-rates' ? <TaxRatesPage /> :
                      route.path === '/admin/finance/processors' ? <ProcessorsPage /> :
                      route.path === '/admin/finance/invoices' ? <InvoicesPage /> :
                      route.path === '/admin/finance/payments' ? <PaymentsPage /> :
                      route.path === '/admin/finance/promotions' ? <PromotionsPage /> :
                      route.path === '/admin/reviews' ? <ReviewsPage /> :
                      route.path === '/admin/media' ? <MediaPage /> :
                      route.path === '/admin/sms-assistant' ? <SmsAssistantPage /> :
                      route.path === '/admin/configuration/additional-fields' ? <AdditionalFieldsPage /> :
                      route.path === '/admin/notifications/messages' ? <MessagesPage /> :
                      route.path === '/admin/notifications/templates' ? <TemplatesPage /> :
                      route.path === '/admin/notifications/reminders' ? <RemindersPage /> :
                      route.path === '/admin/settings/business' ? <BusinessSettings /> :
                      route.path === '/admin/settings/modules' ? <TenantModulesPage /> :
                      route.path === '/admin/settings/plan-billing' || route.path === '/admin/plan-billing' ? <PlanBillingPage /> :
                      route.path === '/admin/platform-billing' ? <PlatformBillingConsolePage /> :
                      route.path === '/admin/tenants' ? <TenantsPage /> :
                      route.path === '/admin/settings/webhooks' ? <WebhooksSettings /> :
                      route.path === '/admin/settings/plugins' ? <PluginsSettings /> :
                      route.path === '/admin/compliance/gdpr' ? <GDPRPage /> :
                      route.path === '/admin/audit' ? <AuditLogsPage /> :
                      route.path === '/admin/system' ? <SystemPage /> :
                      route.path === '/admin/telemetry' ? <TelemetryPage /> :
                      route.path === '/admin/simulation-harness' ? <SimulationHarnessPage /> :
                      route.path === '/admin/coding-cockpit' ? <CodingCockpitPage /> :
                      route.path === '/admin/resident-agent' ? <Navigate to="/admin/coding-cockpit" replace /> :
                      route.path === '/admin/coding-studio' ? <Navigate to="/admin/coding-cockpit?tab=workbench" replace /> :
                      route.path === '/admin/assistant-studio' ? <AssistantStudioPage /> :
                      route.path === '/admin/business-assistant' ? <BusinessAssistantPage /> :
                      route.path === '/admin/website' ? <WebsiteBuilderPage /> :
                      <RoutePlaceholder title={route.title} />
                    }
                  />
                ))}
                <Route path="/admin/assistant-studio" element={<AssistantStudioPage />} />
                <Route path="/admin/business-assistant" element={<BusinessAssistantPage />} />
                <Route path="/admin/gpt-live" element={<Navigate to="/admin/business-assistant" replace />} />
                <Route path="/admin/assistant-studio/:tab" element={<AssistantStudioPage />} />
                <Route path="/admin/coding-cockpit" element={<CodingCockpitPage />} />
                <Route path="/admin/coding-cockpit-v2" element={<CodexSupervisorPage />} />
                <Route path="/admin/resident-agent" element={<Navigate to="/admin/coding-cockpit" replace />} />
                <Route path="/admin/coding-studio" element={<Navigate to="/admin/coding-cockpit?tab=workbench" replace />} />
                <Route path="/admin/settings/modules" element={<TenantModulesPage />} />
                <Route path="/admin/settings/plan-billing" element={<PlanBillingPage />} />
                <Route path="/admin/plan-billing" element={<PlanBillingPage />} />
                <Route path="/admin/platform-billing" element={<PlatformBillingConsolePage />} />
                <Route path="/admin/tenants" element={<TenantsPage />} />
                <Route path="/admin/onboarding" element={<Navigate to="/admin/settings/business" replace />} />
                <Route path="/admin/website" element={<WebsiteBuilderPage />} />
                <Route path="/admin/relationships-matrix" element={<RelationshipsMatrixPage />} />

                <Route path="/admin/relationships-tree" element={<RelationshipsTreePage />} />
                <Route path="/admin/booking-forms/:formId" element={<BookingFormEditorPage />} />
                <Route path="/admin/catalog" element={<Navigate to="/admin/catalog/services" replace />} />
                <Route path="/admin/services" element={<Navigate to="/admin/catalog/services" replace />} />
                <Route path="/admin/providers" element={<Navigate to="/admin/catalog/providers" replace />} />
                <Route path="/admin/categories" element={<Navigate to="/admin/catalog/categories" replace />} />
                <Route path="/admin/locations" element={<Navigate to="/admin/catalog/locations" replace />} />
                <Route path="/admin/workdays" element={<Navigate to="/admin/schedule/workdays" replace />} />
                <Route path="/admin/invoices" element={<Navigate to="/admin/finance/invoices" replace />} />
                <Route path="/admin/payments" element={<Navigate to="/admin/finance/payments" replace />} />
                <Route path="/admin/settings" element={<Navigate to="/admin/settings/business" replace />} />
                <Route path="/admin/schedule" element={<Navigate to="/admin/schedule/workdays" replace />} />
                <Route path="/admin/finance" element={<Navigate to="/admin/finance/invoices" replace />} />
                <Route path="/admin/notifications" element={<Navigate to="/admin/notifications/messages" replace />} />
                <Route path="/admin/compliance" element={<Navigate to="/admin/compliance/gdpr" replace />} />
                <Route path="/admin/configuration" element={<Navigate to="/admin/configuration/additional-fields" replace />} />
                <Route path="/admin/telemetry" element={<TelemetryPage />} />
                <Route path="/admin/simulation-harness" element={<SimulationHarnessPage />} />
              </Route>
            </Route>
            <Route
              path="/portal/login"
              element={
                <ClientPortalProvider>
                  <PortalLoginPage />
                </ClientPortalProvider>
              }
            />
            <Route
              path="/portal"
              element={
                <ClientPortalProvider>
                  <PortalDashboardPage />
                </ClientPortalProvider>
              }
            />
            <Route
              path="/portal/:subdomain"
              element={
                <ClientPortalProvider>
                  <PortalDashboardPage />
                </ClientPortalProvider>
              }
            />
            <Route path="/site" element={<PublicWebsitePage />} />
            <Route path="/site/:subdomain" element={<PublicWebsitePage />} />
            <Route path="/directory" element={<UmbrellaDirectoryPage />} />

            {/* Public Self-Service Sign-Up, Invitation Acceptance & Pricing */}
            <Route path="/join" element={<SignupPage />} />
            <Route path="/signup" element={<SignupPage />} />
            <Route path="/register" element={<SignupPage />} />
            <Route path="/pricing" element={<SignupPage defaultTab="pricing" />} />
            <Route path="/invite" element={<SignupPage />} />
            <Route path="/invite/accept" element={<SignupPage />} />
            <Route path="/invitations/accept" element={<SignupPage />} />
            <Route path="/onboarding" element={<Navigate to="/join" replace />} />

            <Route path="/book/*" element={<PublicBookingPage />} />
            <Route path="/book" element={<PublicBookingPage />} />
            <Route path="/booking" element={<PublicBookingPage />} />
            <Route path="/public/upload" element={<PublicUploadPage />} />
            <Route path="/book/upload" element={<PublicUploadPage />} />
            <Route path="/arrive" element={<ArrivalPage />} />
            <Route path="/arrive/:token" element={<ArrivalPage />} />
            <Route path="/call" element={<ArrivalPage />} />
            <Route path="/call/:token" element={<ArrivalPage />} />
            <Route path="/bookings" element={<Navigate to="/admin/calendar" replace />} />
            <Route path="/arrivals" element={<Navigate to="/admin/sms-assistant?tab=arrivals" replace />} />
            <Route path="/403" element={<ErrorPage code="403" title="Permission denied" />} />
            <Route path="/404" element={<ErrorPage code="404" title="Page not found" />} />
            <Route path="/" element={<RootRoute />} />
            <Route path="*" element={<Navigate to="/404" replace />} />
          </Routes>
        </Suspense>
        </TranslationProvider>
      </AuthProvider>
      <Toaster richColors position="top-right" />
    </BrowserRouter>
  )
}

export default App
