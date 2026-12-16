import { useCallback, useEffect, useState } from "react"
import { apiClient } from "@/lib/api"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Switch } from "@/components/ui/switch"
import { Label } from "@/components/ui/label"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import {
  AlertCircle,
  Calendar,
  CheckCircle2,
  Clock,
  ExternalLink,
  Info,
  Loader2,
  RefreshCw,
  Unlink,
} from "lucide-react"
import { toast } from "sonner"

interface GoogleCalendarConnectionMetadata {
  id: number
  provider_id: number | null
  google_account_email: string
  calendar_id: string
  sync_enabled: boolean
  last_synced_at: string | null
  last_sync_error: string | null
}

interface GoogleCalendarStatusData {
  configured: boolean
  connected: boolean
  connection: GoogleCalendarConnectionMetadata | null
  busy_block_count: number
}

interface GoogleCalendarListItem {
  id: string
  summary: string
  primary?: boolean
  access_role?: string | null
}

interface GoogleCalendarSyncResult {
  pulled: number
  deleted: number
  full_resync: boolean
  last_synced_at?: string | null
}

function formatErrorMessage(err: any, fallback: string): string {
  return err?.data?.detail || err?.message || fallback
}

function formatLastSynced(iso: string | null | undefined): string {
  if (!iso) return "Not yet synced"
  const parsed = new Date(iso)
  if (Number.isNaN(parsed.getTime())) return iso
  return parsed.toLocaleString()
}

export function GoogleCalendarSyncCard() {
  const [status, setStatus] = useState<GoogleCalendarStatusData | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  const [calendars, setCalendars] = useState<GoogleCalendarListItem[]>([])
  const [loadingCalendars, setLoadingCalendars] = useState(false)
  const [calendarsError, setCalendarsError] = useState<string | null>(null)

  const [connecting, setConnecting] = useState(false)
  const [savingSettings, setSavingSettings] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [disconnecting, setDisconnecting] = useState(false)

  const loadCalendars = useCallback(async () => {
    setLoadingCalendars(true)
    setCalendarsError(null)
    try {
      const res = await apiClient.get<any>("/api/admin/integrations/google-calendar/calendars")
      const items = Array.isArray(res) ? res : (Array.isArray(res?.data) ? res.data : [])
      setCalendars(items)
    } catch (err: any) {
      const msg = formatErrorMessage(err, "Failed to load Google Calendars.")
      setCalendarsError(msg)
    } finally {
      setLoadingCalendars(false)
    }
  }, [])

  const loadStatus = useCallback(async () => {
    setLoading(true)
    setLoadError(null)
    try {
      const res = await apiClient.get<any>("/api/admin/integrations/google-calendar/status")
      const data = (res?.data ?? res) as GoogleCalendarStatusData
      setStatus(data)
      if (data?.connected) {
        void loadCalendars()
      } else {
        setCalendars([])
        setCalendarsError(null)
      }
    } catch (err: any) {
      setLoadError(formatErrorMessage(err, "Failed to load Google Calendar sync status."))
    } finally {
      setLoading(false)
    }
  }, [loadCalendars])

  useEffect(() => {
    if (typeof window !== "undefined") {
      const params = new URLSearchParams(window.location.search)
      const gcalResult = params.get("gcal")
      const reason = params.get("reason")
      if (gcalResult === "connected") {
        toast.success("Google Calendar connected.")
      } else if (gcalResult === "error") {
        const suffix = reason ? ` (${reason.replace(/_/g, " ")})` : ""
        toast.error(`Google Calendar connection failed${suffix}.`)
      }
      if (gcalResult !== null || reason !== null) {
        params.delete("gcal")
        params.delete("reason")
        const nextQuery = params.toString()
        const nextUrl = `${window.location.pathname}${nextQuery ? `?${nextQuery}` : ""}${window.location.hash}`
        window.history.replaceState({}, "", nextUrl)
      }
    }
    void loadStatus()
  }, [loadStatus])

  const handleConnect = async () => {
    if (connecting) return
    setConnecting(true)
    try {
      const res = await apiClient.post<any>("/api/admin/integrations/google-calendar/connect", {})
      const authUrl = res?.data?.auth_url ?? res?.auth_url
      if (!authUrl || typeof authUrl !== "string") {
        throw new Error("Server did not return a Google OAuth authorization URL.")
      }
      window.location.assign(authUrl)
    } catch (err: any) {
      toast.error(formatErrorMessage(err, "Failed to start Google Calendar connection."))
      setConnecting(false)
    }
  }

  const handleCalendarChange = async (nextCalendarId: string) => {
    if (!status?.connection || savingSettings) return
    setSavingSettings(true)
    try {
      const res = await apiClient.put<any>("/api/admin/integrations/google-calendar/settings", {
        calendar_id: nextCalendarId,
      })
      const updated = (res?.data ?? res) as GoogleCalendarConnectionMetadata
      setStatus((prev) =>
        prev
          ? {
              ...prev,
              connection: updated,
            }
          : prev,
      )
      toast.success("Target Google Calendar updated.")
      void loadStatus()
    } catch (err: any) {
      toast.error(formatErrorMessage(err, "Failed to update target calendar."))
    } finally {
      setSavingSettings(false)
    }
  }

  const handleToggleSync = async (checked: boolean) => {
    if (!status?.connection || savingSettings) return
    setSavingSettings(true)
    try {
      const res = await apiClient.put<any>("/api/admin/integrations/google-calendar/settings", {
        sync_enabled: checked,
      })
      const updated = (res?.data ?? res) as GoogleCalendarConnectionMetadata
      setStatus((prev) =>
        prev
          ? {
              ...prev,
              connection: updated,
            }
          : prev,
      )
      toast.success(checked ? "2-Way Google Calendar sync enabled." : "2-Way Google Calendar sync paused.")
    } catch (err: any) {
      toast.error(formatErrorMessage(err, "Failed to update sync setting."))
    } finally {
      setSavingSettings(false)
    }
  }

  const handleSyncNow = async () => {
    if (syncing) return
    setSyncing(true)
    try {
      const res = await apiClient.post<any>("/api/admin/integrations/google-calendar/sync-now", {})
      const result = (res?.data ?? res) as GoogleCalendarSyncResult
      const pulled = Number(result?.pulled ?? 0)
      const deleted = Number(result?.deleted ?? 0)
      toast.success(
        `Google Calendar synced (${pulled} busy block${pulled === 1 ? "" : "s"} updated, ${deleted} removed).`,
      )
      await loadStatus()
    } catch (err: any) {
      toast.error(formatErrorMessage(err, "Google Calendar sync failed."))
      await loadStatus()
    } finally {
      setSyncing(false)
    }
  }

  const handleDisconnect = async () => {
    if (disconnecting) return
    setDisconnecting(true)
    try {
      await apiClient.delete("/api/admin/integrations/google-calendar/disconnect")
      setCalendars([])
      setCalendarsError(null)
      toast.success("Google Calendar disconnected.")
      await loadStatus()
    } catch (err: any) {
      toast.error(formatErrorMessage(err, "Failed to disconnect Google Calendar."))
    } finally {
      setDisconnecting(false)
    }
  }

  const connection = status?.connection ?? null
  const isBusy = connecting || savingSettings || syncing || disconnecting

  return (
    <Card className="shadow-xs">
      <CardHeader className="pb-3">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
          <div>
            <CardTitle className="text-base sm:text-lg flex items-center gap-2">
              <Calendar className="h-4 w-4 text-primary" />
              <span>Google Calendar 2-Way Sync</span>
            </CardTitle>
            <CardDescription className="text-xs mt-1">
              Push confirmed bookings to Google Calendar and automatically block availability from external busy events.
            </CardDescription>
          </div>
          {!loading && status && (
            <div className="flex items-center gap-2">
              {status.connected && connection ? (
                <Badge className="bg-emerald-600/15 text-emerald-700 dark:text-emerald-400 border border-emerald-600/25 gap-1 font-medium">
                  <CheckCircle2 className="h-3.5 w-3.5" />
                  Connected
                </Badge>
              ) : !status.configured ? (
                <Badge variant="secondary" className="text-xs font-medium">
                  Not Configured
                </Badge>
              ) : (
                <Badge variant="outline" className="text-xs font-medium">
                  Disconnected
                </Badge>
              )}
            </div>
          )}
        </div>
      </CardHeader>

      <CardContent className="space-y-4">
        {loading ? (
          <div className="space-y-3">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-2/3" />
          </div>
        ) : loadError ? (
          <div className="rounded-lg border border-destructive/30 bg-destructive/5 p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
            <div className="flex items-start gap-2.5 text-sm text-destructive">
              <AlertCircle className="h-4 w-4 shrink-0 mt-0.5" />
              <span>{loadError}</span>
            </div>
            <Button variant="outline" size="sm" onClick={() => void loadStatus()}>
              <RefreshCw className="h-3.5 w-3.5 mr-1.5" />
              Retry
            </Button>
          </div>
        ) : status && !status.configured ? (
          <div className="space-y-3">
            <div className="rounded-lg border border-amber-500/30 bg-amber-500/10 p-3.5 flex items-start gap-2.5 text-xs text-amber-800 dark:text-amber-300">
              <Info className="h-4 w-4 shrink-0 mt-0.5" />
              <div className="space-y-1">
                <p className="font-semibold">Google Calendar OAuth is not configured on this server.</p>
                <p>
                  Set <code>GOOGLE_CLIENT_ID</code> and <code>GOOGLE_CLIENT_SECRET</code> in the backend environment
                  before connecting a Google account.
                </p>
              </div>
            </div>
            <Button disabled className="gap-2">
              <ExternalLink className="h-4 w-4" />
              Connect Google Calendar
            </Button>
          </div>
        ) : status && !status.connected ? (
          <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 rounded-lg border bg-muted/20 p-4">
            <div className="space-y-1">
              <p className="text-sm font-medium">Connect your Google account</p>
              <p className="text-xs text-muted-foreground">
                FastAPI Bookings will sync appointments to your selected calendar and import external busy periods as
                read-only blocks.
              </p>
            </div>
            <Button onClick={() => void handleConnect()} disabled={isBusy} className="gap-2 shrink-0">
              {connecting ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <ExternalLink className="h-4 w-4" />
              )}
              {connecting ? "Redirecting..." : "Connect Google Calendar"}
            </Button>
          </div>
        ) : status && connection ? (
          <div className="space-y-4">
            {/* Connected Account & Busy Block Count */}
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border bg-muted/20 px-3.5 py-2.5">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                  Google Account
                </span>
                <Badge variant="secondary" className="font-mono text-xs">
                  {connection.google_account_email}
                </Badge>
              </div>
              <Badge variant="outline" className="text-xs gap-1">
                <Clock className="h-3 w-3 text-muted-foreground" />
                {status.busy_block_count} busy block{status.busy_block_count === 1 ? "" : "s"}
              </Badge>
            </div>

            {/* Explicit Last Sync Error Banner */}
            {connection.last_sync_error && (
              <div className="rounded-lg border border-destructive/40 bg-destructive/10 p-3.5 flex items-start gap-2.5 text-xs text-destructive">
                <AlertCircle className="h-4 w-4 shrink-0 mt-0.5" />
                <div className="space-y-0.5">
                  <p className="font-semibold">Last Sync Error</p>
                  <p>{connection.last_sync_error}</p>
                </div>
              </div>
            )}

            {/* Target Calendar Selector */}
            <div className="space-y-1.5">
              <Label
                htmlFor="gcal-target-calendar"
                className="text-xs font-semibold uppercase tracking-wider text-muted-foreground"
              >
                Target Google Calendar
              </Label>
              <div className="flex items-center gap-2">
                <Select
                  value={connection.calendar_id}
                  onValueChange={(value) => void handleCalendarChange(value)}
                  disabled={isBusy || loadingCalendars}
                >
                  <SelectTrigger id="gcal-target-calendar" className="h-10">
                    <SelectValue placeholder="Select a Google Calendar" />
                  </SelectTrigger>
                  <SelectContent>
                    {calendars.length > 0 ? (
                      calendars.map((cal) => (
                        <SelectItem key={cal.id} value={cal.id}>
                          {cal.summary}
                          {cal.primary ? " (Primary)" : ""}
                        </SelectItem>
                      ))
                    ) : (
                      <SelectItem value={connection.calendar_id}>
                        {connection.calendar_id === "primary" ? "Primary Calendar" : connection.calendar_id}
                      </SelectItem>
                    )}
                  </SelectContent>
                </Select>
                {loadingCalendars && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground shrink-0" />}
              </div>
              {calendarsError && (
                <div className="flex items-center justify-between gap-2 text-xs text-destructive pt-1">
                  <span>{calendarsError}</span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2 text-xs"
                    onClick={() => void loadCalendars()}
                    disabled={loadingCalendars}
                  >
                    Retry
                  </Button>
                </div>
              )}
            </div>

            {/* 2-Way Sync Switch */}
            <div className="flex items-center justify-between rounded-lg border bg-muted/20 p-3.5">
              <div className="space-y-0.5 pr-4">
                <Label htmlFor="gcal-sync-enabled" className="text-xs font-semibold cursor-pointer">
                  Enable 2-Way Sync
                </Label>
                <p className="text-[11px] text-muted-foreground">
                  Sync new, updated, and cancelled bookings to Google Calendar and block external busy times from
                  availability.
                </p>
              </div>
              <Switch
                id="gcal-sync-enabled"
                checked={connection.sync_enabled}
                disabled={isBusy}
                onCheckedChange={(checked) => void handleToggleSync(checked)}
              />
            </div>

            {/* Footer: Last Synced + Sync Now & Disconnect Actions */}
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pt-1">
              <div className="text-xs text-muted-foreground flex items-center gap-1.5">
                <Clock className="h-3.5 w-3.5" />
                <span>Last synced: {formatLastSynced(connection.last_synced_at)}</span>
              </div>
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => void handleSyncNow()}
                  disabled={isBusy}
                  className="gap-1.5"
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${syncing ? "animate-spin" : ""}`} />
                  {syncing ? "Syncing..." : "Sync Now"}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => void handleDisconnect()}
                  disabled={isBusy}
                  className="gap-1.5 text-destructive hover:text-destructive border-destructive/30 hover:bg-destructive/10"
                >
                  {disconnecting ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <Unlink className="h-3.5 w-3.5" />
                  )}
                  {disconnecting ? "Disconnecting..." : "Disconnect"}
                </Button>
              </div>
            </div>
          </div>
        ) : null}
      </CardContent>
    </Card>
  )
}
