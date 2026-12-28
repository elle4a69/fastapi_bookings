import { useEffect, useMemo, useState } from "react"
import {
  Activity,
  AlertTriangle,
  BookmarkPlus,
  Bot,
  CalendarCheck,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  FastForward,
  FileCode2,
  FlaskConical,
  GitCommitHorizontal,
  History,
  Loader2,
  MessageSquareText,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Save,
  ShieldAlert,
  Square,
  Terminal,
  Trash2,
  UserCheck,
  Users,
  Wrench,
  XCircle,
} from "lucide-react"
import { Link } from "react-router-dom"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Switch } from "@/components/ui/switch"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useSimulation } from "@/context/simulation-context"
import {
  DEFAULT_BEHAVIOR_WEIGHTS,
  formatCheckpointSize,
  formatClosedLoopStopReason,
  formatRemainingSeconds,
  formatVirtualDateTime,
  formatVirtualTime,
  type BehaviorWeights,
  type SimulationCheckpoint,
  type SimulationEvent,
  type SimulationRepairIncident,
} from "@/lib/simulation-api"

type EventFilterTab = "all" | "errors" | "bookings" | "arrivals" | "late_monitor" | "sms"

const BEHAVIOR_FIELDS: Array<{
  key: keyof BehaviorWeights
  label: string
  description: string
}> = [
  { key: "early", label: "Early (10–20m before start)", description: "Arrives 10–20m early before scheduled start" },
  { key: "on_time", label: "On-Time", description: "Books and checks in right on time" },
  { key: "late", label: "Late", description: "Triggers Late-Client Monitor then arrives +12m" },
  { key: "very_late", label: "Very Late", description: "Arrives +30m or triggers no-show workflow" },
  { key: "cancel", label: "Cancel", description: "Cancels booking 45m before start" },
  { key: "reschedule", label: "Reschedule", description: "Requests reschedule via SMS 45m before start" },
  { key: "inquiry_only", label: "Inquiry Only", description: "Chats without completing a booking" },
]

function profileBadgeClass(profile: string): string {
  switch (profile) {
    case "early":
      return "bg-teal-500/15 text-teal-700 dark:text-teal-300 border-teal-500/30"
    case "on_time":
      return "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30"
    case "late":
      return "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30"
    case "very_late":
      return "bg-orange-500/15 text-orange-700 dark:text-orange-300 border-orange-500/30"
    case "cancel":
      return "bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30"
    case "reschedule":
      return "bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border-indigo-500/30"
    default:
      return "bg-slate-500/15 text-slate-700 dark:text-slate-300 border-slate-500/30"
  }
}

function stageBadgeClass(stage: string): string {
  switch (stage) {
    case "arrived":
    case "completed":
      return "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30"
    case "booking_confirmed":
    case "reminded":
    case "en_route":
      return "bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/30"
    case "cancelled":
    case "no_show":
    case "abandoned":
      return "bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30"
    default:
      return "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30"
  }
}

function levelBadgeVariant(level: string): "default" | "secondary" | "destructive" | "outline" {
  if (level === "error") return "destructive"
  if (level === "warn") return "secondary"
  return "outline"
}

function checkpointKindLabel(kind: string): string {
  switch (kind) {
    case "auto":
      return "Auto"
    case "pre_error":
      return "Pre-Error"
    default:
      return "Manual"
  }
}

function checkpointKindBadgeClass(cp: SimulationCheckpoint): string {
  if (cp.kind === "pre_error" || cp.errors_count > 0) {
    return "bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30"
  }
  if (cp.kind === "auto") {
    return "bg-slate-500/15 text-slate-700 dark:text-slate-300 border-slate-500/30"
  }
  return "bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border-indigo-500/30"
}

function checkpointMarkerDotClass(cp: SimulationCheckpoint): string {
  if (cp.kind === "pre_error" || cp.errors_count > 0) {
    return "bg-rose-500 border-rose-200 dark:border-rose-900"
  }
  if (cp.kind === "auto") {
    return "bg-slate-500 border-slate-200 dark:border-slate-800"
  }
  return "bg-indigo-500 border-indigo-200 dark:border-indigo-900"
}

function incidentStatusBadgeClass(status: string): string {
  switch (status) {
    case "fixed":
      return "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30"
    case "in_progress":
      return "bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/30"
    case "pending":
      return "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30"
    case "failed":
      return "bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30"
    default:
      return "bg-slate-500/15 text-slate-700 dark:text-slate-300 border-slate-500/30"
  }
}

function incidentStatusLabel(status: string): string {
  switch (status) {
    case "fixed":
      return "Fixed"
    case "in_progress":
      return "In Progress"
    case "pending":
      return "Pending"
    case "failed":
      return "Failed"
    case "skipped":
      return "Skipped"
    default:
      return status
  }
}

function verificationBadgeClass(status: string | null | undefined): string {
  switch (status) {
    case "verified":
      return "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30"
    case "failed":
      return "bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30"
    case "pending":
      return "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30"
    default:
      return "bg-slate-500/15 text-slate-700 dark:text-slate-300 border-slate-500/30"
  }
}

function matchesEventFilter(event: SimulationEvent, tab: EventFilterTab): boolean {
  switch (tab) {
    case "errors":
      return event.level === "error" || event.category === "error"
    case "bookings":
      return event.category === "booking" || event.category === "reminder"
    case "arrivals":
      return event.category === "arrival"
    case "late_monitor":
      return event.category === "late_monitor"
    case "sms":
      return event.category === "inbound_sms" || event.category === "ai_reply"
    default:
      return true
  }
}

export default function SimulationHarnessPage() {
  const {
    isSandbox,
    isLoaded,
    isLoading,
    isMutating,
    error,
    tenantTimezone,
    session,
    actors,
    events,
    checkpoints,
    incidents,
    activeActorCount,
    refresh,
    refreshIncidents,
    start,
    pause,
    stop,
    step,
    updateConfig,
    reset,
    createCheckpoint,
    rewindCheckpoint,
    deleteCheckpoint,
  } = useSimulation()

  // Local editable configuration state synced from server session
  const [speedMultiplier, setSpeedMultiplier] = useState<number>(15)
  const [spawnInterval, setSpawnInterval] = useState<number>(45)
  const [maxClients, setMaxClients] = useState<number>(8)
  const [weights, setWeights] = useState<BehaviorWeights>(DEFAULT_BEHAVIOR_WEIGHTS)
  const [configDirty, setConfigDirty] = useState<boolean>(false)
  const [weightsDirty, setWeightsDirty] = useState<boolean>(false)

  // Phase 2: Checkpoints & time-travel state
  const [checkpointLabel, setCheckpointLabel] = useState<string>("")
  const [autoCheckpointInterval, setAutoCheckpointInterval] = useState<number>(30)
  const [maxCheckpoints, setMaxCheckpoints] = useState<number>(20)
  const [checkpointConfigDirty, setCheckpointConfigDirty] = useState<boolean>(false)
  const [replayRecordedTurns, setReplayRecordedTurns] = useState<boolean>(false)
  const [simulateProviderActions, setSimulateProviderActions] = useState<boolean>(true)
  const [selectedCheckpointId, setSelectedCheckpointId] = useState<number | null>(null)
  const [pendingRewindCheckpoint, setPendingRewindCheckpoint] =
    useState<SimulationCheckpoint | null>(null)

  const [resetDialogOpen, setResetDialogOpen] = useState<boolean>(false)
  const [eventTab, setEventTab] = useState<EventFilterTab>("all")
  const [expandedEventIds, setExpandedEventIds] = useState<Set<number>>(new Set())

  // Phase 3: Autonomous Closed-Loop repair state
  const [closedLoopMaxMinutes, setClosedLoopMaxMinutes] = useState<number>(60)
  const [closedLoopMaxCycles, setClosedLoopMaxCycles] = useState<number>(5)
  const [closedLoopConfigDirty, setClosedLoopConfigDirty] = useState<boolean>(false)
  const [expandedIncidentIds, setExpandedIncidentIds] = useState<Set<number>>(new Set())

  useEffect(() => {
    if (!session) return
    if (!configDirty) {
      setSpeedMultiplier(Math.round(session.speed_multiplier))
      setSpawnInterval(session.spawn_interval_sim_minutes)
      setMaxClients(session.max_concurrent_clients)
    }
    if (!checkpointConfigDirty) {
      setAutoCheckpointInterval(session.auto_checkpoint_interval_sim_minutes ?? 30)
      setMaxCheckpoints(session.max_checkpoints ?? 20)
    }
    if (!closedLoopConfigDirty) {
      setClosedLoopMaxMinutes(session.closed_loop_max_minutes ?? 60)
      setClosedLoopMaxCycles(session.closed_loop_max_cycles ?? 5)
    }
    setReplayRecordedTurns(Boolean(session.replay_recorded_turns))
    setSimulateProviderActions(session.simulate_provider_actions ?? true)
    if (!weightsDirty && session.behavior_weights) {
      setWeights({
        early: session.behavior_weights.early ?? DEFAULT_BEHAVIOR_WEIGHTS.early,
        on_time: session.behavior_weights.on_time ?? DEFAULT_BEHAVIOR_WEIGHTS.on_time,
        late: session.behavior_weights.late ?? DEFAULT_BEHAVIOR_WEIGHTS.late,
        very_late: session.behavior_weights.very_late ?? DEFAULT_BEHAVIOR_WEIGHTS.very_late,
        cancel: session.behavior_weights.cancel ?? DEFAULT_BEHAVIOR_WEIGHTS.cancel,
        reschedule: session.behavior_weights.reschedule ?? DEFAULT_BEHAVIOR_WEIGHTS.reschedule,
        inquiry_only:
          session.behavior_weights.inquiry_only ?? DEFAULT_BEHAVIOR_WEIGHTS.inquiry_only,
      })
    }
  }, [session, configDirty, checkpointConfigDirty, closedLoopConfigDirty, weightsDirty])

  const totalWeight = useMemo(
    () =>
      weights.early +
      weights.on_time +
      weights.late +
      weights.very_late +
      weights.cancel +
      weights.reschedule +
      weights.inquiry_only,
    [weights],
  )

  const filteredEvents = useMemo(
    () => events.filter((ev) => matchesEventFilter(ev, eventTab)),
    [events, eventTab],
  )

  const chronologicalCheckpoints = useMemo(() => {
    return [...checkpoints].sort((a, b) => {
      const ta = new Date(a.virtual_now).getTime()
      const tb = new Date(b.virtual_now).getTime()
      if (ta !== tb) return ta - tb
      return a.id - b.id
    })
  }, [checkpoints])

  const timelineMarkers = useMemo(() => {
    if (chronologicalCheckpoints.length === 0) return []
    const times = chronologicalCheckpoints.map((cp) => new Date(cp.virtual_now).getTime())
    const nowMs = session?.virtual_now ? new Date(session.virtual_now).getTime() : times[times.length - 1]
    const minMs = Math.min(...times)
    const maxMs = Math.max(nowMs, ...times)
    const span = maxMs - minMs
    return chronologicalCheckpoints.map((cp, idx) => {
      const t = times[idx]
      const pct =
        span > 0
          ? Math.min(96, Math.max(4, ((t - minMs) / span) * 92 + 4))
          : chronologicalCheckpoints.length === 1
            ? 50
            : 4 + (idx / (chronologicalCheckpoints.length - 1)) * 92
      return { checkpoint: cp, leftPct: pct }
    })
  }, [chronologicalCheckpoints, session?.virtual_now])

  const toggleEventDetails = (eventId: number) => {
    setExpandedEventIds((prev) => {
      const next = new Set(prev)
      if (next.has(eventId)) {
        next.delete(eventId)
      } else {
        next.add(eventId)
      }
      return next
    })
  }

  const toggleIncidentDetails = (incidentId: number) => {
    setExpandedIncidentIds((prev) => {
      const next = new Set(prev)
      if (next.has(incidentId)) {
        next.delete(incidentId)
      } else {
        next.add(incidentId)
      }
      return next
    })
  }

  const handleToggleClosedLoop = async (checked: boolean) => {
    await updateConfig({
      autonomous_closed_loop: checked,
      closed_loop_max_minutes: Math.min(240, Math.max(5, closedLoopMaxMinutes)),
      closed_loop_max_cycles: Math.min(20, Math.max(1, closedLoopMaxCycles)),
    })
  }

  const handleSaveClosedLoopConfig = async () => {
    const ok = await updateConfig({
      closed_loop_max_minutes: Math.min(240, Math.max(5, closedLoopMaxMinutes)),
      closed_loop_max_cycles: Math.min(20, Math.max(1, closedLoopMaxCycles)),
    })
    if (ok) {
      setClosedLoopConfigDirty(false)
    }
  }

  const handleSavePlaybackConfig = async () => {
    const ok = await updateConfig({
      speed_multiplier: Math.min(240, Math.max(1, speedMultiplier)),
      spawn_interval_sim_minutes: Math.min(240, Math.max(5, spawnInterval)),
      max_concurrent_clients: Math.min(25, Math.max(1, maxClients)),
    })
    if (ok) {
      setConfigDirty(false)
    }
  }

  const handleSaveWeights = async () => {
    const ok = await updateConfig({
      behavior_weights: weights,
    })
    if (ok) {
      setWeightsDirty(false)
    }
  }

  const handleSaveCheckpointConfig = async () => {
    const ok = await updateConfig({
      auto_checkpoint_interval_sim_minutes: Math.min(240, Math.max(0, autoCheckpointInterval)),
      max_checkpoints: Math.min(100, Math.max(1, maxCheckpoints)),
    })
    if (ok) {
      setCheckpointConfigDirty(false)
    }
  }

  const handleCreateManualCheckpoint = async () => {
    const created = await createCheckpoint(checkpointLabel)
    if (created) {
      setCheckpointLabel("")
      setSelectedCheckpointId(created.id)
    }
  }

  const handleToggleReplayTurns = async (checked: boolean) => {
    setReplayRecordedTurns(checked)
    await updateConfig({ replay_recorded_turns: checked })
  }

  const handleToggleSimulateProviderActions = async (checked: boolean) => {
    const previous = simulateProviderActions
    setSimulateProviderActions(checked)
    const ok = await updateConfig({ simulate_provider_actions: checked })
    if (!ok) {
      setSimulateProviderActions(previous)
    }
  }

  const handleConfirmRewind = async () => {
    if (!pendingRewindCheckpoint) return
    const ok = await rewindCheckpoint(pendingRewindCheckpoint.id, replayRecordedTurns)
    if (ok) {
      setPendingRewindCheckpoint(null)
    }
  }

  const handleConfirmReset = async () => {
    const ok = await reset()
    if (ok) {
      setResetDialogOpen(false)
      setConfigDirty(false)
      setWeightsDirty(false)
      setCheckpointConfigDirty(false)
      setClosedLoopConfigDirty(false)
      setSelectedCheckpointId(null)
      setPendingRewindCheckpoint(null)
      setExpandedEventIds(new Set())
    }
  }

  if (!isLoaded) {
    return (
      <div className="mx-auto flex max-w-6xl items-center justify-center py-16 text-sm text-muted-foreground">
        <RefreshCw className="mr-2 h-4 w-4 animate-spin" />
        Loading simulation harness state...
      </div>
    )
  }

  if (!isSandbox) {
    return (
      <div className="mx-auto max-w-2xl py-10">
        <Card className="border-amber-500/40">
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-lg">
              <ShieldAlert className="h-5 w-5 text-amber-500" />
              Sandbox Tenant Required
            </CardTitle>
            <CardDescription>
              The Lifecycle Simulation Harness is strictly isolated to sandbox tenants
              (<code className="rounded bg-muted px-1 py-0.5">is_sandbox = true</code>).
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-sm text-muted-foreground">
            <p>
              This workspace is a live production tenant. Simulation controls, synthetic
              client actors, and virtual clock overrides are disabled here to protect real
              bookings, SMS threads, and customer records.
            </p>
            <p>
              Sign into your cloned simulation tenant (for example,{" "}
              <code className="rounded bg-muted px-1 py-0.5">tori-sim.localhost</code>) to
              run end-to-end lifecycle simulations.
            </p>
          </CardContent>
        </Card>
      </div>
    )
  }

  if (!session) {
    return (
      <div className="mx-auto max-w-2xl py-10">
        <Card>
          <CardHeader>
            <CardTitle>Simulation Session Not Initialized</CardTitle>
            <CardDescription>
              This sandbox tenant does not have an active simulation session record yet.
            </CardDescription>
          </CardHeader>
          <CardContent className="flex items-center gap-3">
            <Button disabled={isMutating} onClick={() => void reset()}>
              <RotateCcw className="mr-2 h-4 w-4" />
              Initialize Clean Day
            </Button>
            <Button variant="outline" disabled={isLoading} onClick={() => void refresh()}>
              <RefreshCw className="mr-2 h-4 w-4" />
              Refresh
            </Button>
          </CardContent>
        </Card>
      </div>
    )
  }

  const isRunning = session.status === "running"
  const isPaused = session.status === "paused"
  const canStep = !isRunning && !isMutating
  const closedLoopEnabled = Boolean(session.autonomous_closed_loop)
  const watcherOnline = Boolean(session.watcher_online)
  const cyclesUsed = session.closed_loop_cycles_used ?? 0
  const maxCycles = session.closed_loop_max_cycles ?? 5
  const remainingLabel =
    session.closed_loop_remaining_seconds != null
      ? formatRemainingSeconds(session.closed_loop_remaining_seconds)
      : closedLoopEnabled
        ? `${session.closed_loop_max_minutes ?? 60}m`
        : "—"
  const stopReason = session.closed_loop_stop_reason
  const pendingIncidentsCount =
    session.pending_incidents_count ??
    incidents.filter((inc) => inc.status === "pending" || inc.status === "in_progress").length
  const fixedIncidentsCount =
    session.fixed_incidents_count ??
    incidents.filter((inc) => inc.status === "fixed").length

  return (
    <div className="mx-auto flex w-full max-w-7xl flex-col gap-5 pb-8">
      {/* Page Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <Badge
              variant="outline"
              className="border-amber-500/50 bg-amber-500/15 text-amber-700 dark:text-amber-300 gap-1"
            >
              <FlaskConical className="h-3.5 w-3.5" />
              SANDBOX
            </Badge>
            <span className="text-xs text-muted-foreground">
              Timezone: {tenantTimezone} · Run Epoch #{session.run_epoch}
            </span>
          </div>
          <h1 className="mt-1 text-2xl font-bold tracking-tight">
            Lifecycle Simulation Harness
          </h1>
          <p className="text-sm text-muted-foreground">
            Drive accelerated end-to-end synthetic client SMS conversations, bookings,
            reminders, arrivals, and late-client workflows against real backend services.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            disabled={isLoading}
            onClick={() => void refresh()}
          >
            <RefreshCw className={`mr-1.5 h-3.5 w-3.5 ${isLoading ? "animate-spin" : ""}`} />
            Refresh
          </Button>
          <Button
            variant="destructive"
            size="sm"
            disabled={isMutating}
            onClick={() => setResetDialogOpen(true)}
          >
            <RotateCcw className="mr-1.5 h-3.5 w-3.5" />
            Reset Sandbox
          </Button>
        </div>
      </div>

      {/* Error Alert Banner */}
      {(error || session.last_error) && (
        <Card className="border-destructive/50 bg-destructive/5">
          <CardContent className="flex items-start gap-2.5 py-3 text-sm text-destructive">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <div className="min-w-0 flex-1">
              <p className="font-semibold">Simulation Error Detected</p>
              <p className="break-words text-xs opacity-90">
                {error || session.last_error}
              </p>
            </div>
          </CardContent>
        </Card>
      )}

      {/* KPI Strip */}
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
        <Card>
          <CardContent className="p-3.5">
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>Virtual Clock</span>
              <Clock className="h-3.5 w-3.5 text-indigo-500" />
            </div>
            <p className="mt-1.5 font-mono text-xs font-semibold leading-snug">
              {formatVirtualDateTime(session.virtual_now, tenantTimezone)}
            </p>
          </CardContent>
        </Card>

        <Card>
          <CardContent className="p-3.5">
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>Active Clients</span>
              <Users className="h-3.5 w-3.5 text-indigo-500" />
            </div>
            <p className="mt-1 text-xl font-bold">
              {activeActorCount}{" "}
              <span className="text-xs font-normal text-muted-foreground">
                / {session.max_concurrent_clients}
              </span>
            </p>
          </CardContent>
        </Card>

        <Card>
          <CardContent className="p-3.5">
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>Spawned</span>
              <Activity className="h-3.5 w-3.5 text-violet-500" />
            </div>
            <p className="mt-1 text-xl font-bold">{session.total_clients_spawned}</p>
          </CardContent>
        </Card>

        <Card>
          <CardContent className="p-3.5">
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>Bookings</span>
              <CalendarCheck className="h-3.5 w-3.5 text-emerald-500" />
            </div>
            <p className="mt-1 text-xl font-bold">{session.total_bookings_created}</p>
          </CardContent>
        </Card>

        <Card>
          <CardContent className="p-3.5">
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>Arrivals</span>
              <UserCheck className="h-3.5 w-3.5 text-sky-500" />
            </div>
            <p className="mt-1 text-xl font-bold">{session.total_arrivals_completed}</p>
          </CardContent>
        </Card>

        <Card className={session.total_errors > 0 ? "border-destructive/40" : ""}>
          <CardContent className="p-3.5">
            <div className="flex items-center justify-between text-xs text-muted-foreground">
              <span>Errors</span>
              <AlertTriangle
                className={`h-3.5 w-3.5 ${
                  session.total_errors > 0 ? "text-destructive" : "text-muted-foreground"
                }`}
              />
            </div>
            <p
              className={`mt-1 text-xl font-bold ${
                session.total_errors > 0 ? "text-destructive" : ""
              }`}
            >
              {session.total_errors}
            </p>
          </CardContent>
        </Card>
      </div>

      {/* Controls & Behavioral Mix Grid */}
      <div className="grid gap-4 lg:grid-cols-2">
        {/* Playback & Speed Controls */}
        <Card>
          <CardHeader className="pb-3">
            <CardTitle className="text-base">Clock &amp; Playback Controls</CardTitle>
            <CardDescription>
              Control continuous accelerated execution or step deterministically in 5-minute
              sub-ticks.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            {/* Playback Buttons */}
            <div className="flex flex-wrap items-center gap-2">
              {!isRunning ? (
                <Button disabled={isMutating} onClick={() => void start()}>
                  <Play className="mr-1.5 h-4 w-4" />
                  {isPaused ? "Resume" : "Start"}
                </Button>
              ) : (
                <Button variant="secondary" disabled={isMutating} onClick={() => void pause()}>
                  <Pause className="mr-1.5 h-4 w-4" />
                  Pause
                </Button>
              )}

              <Button
                variant="outline"
                disabled={isMutating || session.status === "stopped"}
                onClick={() => void stop()}
              >
                <Square className="mr-1.5 h-4 w-4" />
                Stop
              </Button>

              <div className="ml-auto flex flex-wrap items-center gap-1.5">
                {[5, 15, 60].map((mins) => (
                  <Button
                    key={mins}
                    size="sm"
                    variant="outline"
                    disabled={!canStep}
                    title={
                      isRunning
                        ? "Pause simulation before stepping"
                        : `Advance virtual clock by +${mins} minutes`
                    }
                    onClick={() => void step(mins)}
                  >
                    <FastForward className="mr-1 h-3.5 w-3.5" />
                    +{mins}m
                  </Button>
                ))}
              </div>
            </div>

            {/* Speed Slider */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-xs">
                <Label htmlFor="sim-speed-slider">Speed Multiplier</Label>
                <span className="font-mono font-semibold">{speedMultiplier}x</span>
              </div>
              <input
                id="sim-speed-slider"
                type="range"
                min={1}
                max={240}
                step={1}
                value={speedMultiplier}
                onChange={(e) => {
                  setSpeedMultiplier(Number(e.target.value))
                  setConfigDirty(true)
                }}
                className="w-full accent-primary cursor-pointer"
              />
              <div className="flex justify-between text-[11px] text-muted-foreground">
                <span>1x (real-time)</span>
                <span>15x</span>
                <span>60x</span>
                <span>240x</span>
              </div>
            </div>

            {/* Spawn Interval & Max Concurrent Clients */}
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label htmlFor="sim-spawn-interval" className="text-xs">
                  Spawn Interval (sim mins)
                </Label>
                <Input
                  id="sim-spawn-interval"
                  type="number"
                  min={5}
                  max={240}
                  value={spawnInterval}
                  onChange={(e) => {
                    setSpawnInterval(Math.max(5, Number(e.target.value) || 5))
                    setConfigDirty(true)
                  }}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="sim-max-clients" className="text-xs">
                  Max Concurrent Clients
                </Label>
                <Input
                  id="sim-max-clients"
                  type="number"
                  min={1}
                  max={25}
                  value={maxClients}
                  onChange={(e) => {
                    setMaxClients(Math.max(1, Math.min(25, Number(e.target.value) || 1)))
                    setConfigDirty(true)
                  }}
                />
              </div>
            </div>

            {/* Simulated Provider Auto-Pilot Toggle */}
            <div className="flex items-center justify-between gap-3 rounded-lg border bg-muted/30 px-3 py-2.5">
              <div className="space-y-0.5">
                <Label
                  htmlFor="sim-provider-autopilot-switch"
                  className="text-xs font-medium cursor-pointer"
                >
                  Simulated Provider Auto-Pilot
                </Label>
                <p className="text-[11px] text-muted-foreground leading-tight">
                  Automatically acknowledges arrivals, sends discreet delay/ready room instructions
                  when free, and closes sessions. Turn off to click manually.
                </p>
              </div>
              <Switch
                id="sim-provider-autopilot-switch"
                checked={simulateProviderActions}
                disabled={isMutating}
                onCheckedChange={(checked) => void handleToggleSimulateProviderActions(checked)}
              />
            </div>

            <div className="flex items-center justify-between pt-1">
              <span className="text-xs text-muted-foreground">
                Next spawn: {formatVirtualTime(session.next_spawn_at, tenantTimezone)}
              </span>
              <Button
                size="sm"
                disabled={isMutating || !configDirty}
                onClick={() => void handleSavePlaybackConfig()}
              >
                <Save className="mr-1.5 h-3.5 w-3.5" />
                Save Controls
              </Button>
            </div>
          </CardContent>
        </Card>

        {/* Behavior Weights Card */}
        <Card>
          <CardHeader className="pb-3">
            <div className="flex items-center justify-between">
              <div>
                <CardTitle className="text-base">Behavior Profile Weights</CardTitle>
                <CardDescription>
                  Weighted probability mix assigned to newly spawned synthetic clients.
                </CardDescription>
              </div>
              <Badge variant={totalWeight > 0 ? "secondary" : "destructive"}>
                Total: {totalWeight}
              </Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-3">
            {BEHAVIOR_FIELDS.map((field) => {
              const val = weights[field.key]
              const pct = totalWeight > 0 ? Math.round((val / totalWeight) * 100) : 0
              return (
                <div key={field.key} className="space-y-1">
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <div>
                      <span className="font-medium">{field.label}</span>
                      <span className="ml-1.5 text-[11px] text-muted-foreground hidden sm:inline">
                        — {field.description}
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      <span className="w-9 text-right font-mono text-[11px] text-muted-foreground">
                        {pct}%
                      </span>
                      <Input
                        type="number"
                        min={0}
                        max={100}
                        value={val}
                        aria-label={`${field.label} weight`}
                        onChange={(e) => {
                          const nextVal = Math.max(0, Math.min(100, Number(e.target.value) || 0))
                          setWeights((prev) => ({ ...prev, [field.key]: nextVal }))
                          setWeightsDirty(true)
                        }}
                        className="h-7 w-16 text-right font-mono text-xs"
                      />
                    </div>
                  </div>
                  <input
                    type="range"
                    min={0}
                    max={100}
                    step={1}
                    value={val}
                    aria-label={`${field.label} weight slider`}
                    onChange={(e) => {
                      const nextVal = Number(e.target.value)
                      setWeights((prev) => ({ ...prev, [field.key]: nextVal }))
                      setWeightsDirty(true)
                    }}
                    className="h-1.5 w-full accent-primary cursor-pointer"
                  />
                </div>
              )
            })}

            <div className="flex justify-end pt-1">
              <Button
                size="sm"
                disabled={isMutating || !weightsDirty || totalWeight <= 0}
                onClick={() => void handleSaveWeights()}
              >
                <Save className="mr-1.5 h-3.5 w-3.5" />
                Save Behavior Mix
              </Button>
            </div>
          </CardContent>
        </Card>
      </div>

      {/* Autonomous Closed Loop Control Card */}
      <Card className={closedLoopEnabled ? "border-indigo-500/40" : ""}>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <CardTitle className="flex items-center gap-2 text-base">
                <Bot className="h-4 w-4 text-indigo-500" />
                Autonomous Closed Loop
              </CardTitle>
              <CardDescription>
                Automatically pause on errors, capture a{" "}
                <code className="rounded bg-muted px-1 py-0.5 text-[11px]">pre_error</code>{" "}
                checkpoint, dispatch the local repair watcher to fix, test, audit, deploy,
                and rewind with replay enabled.
              </CardDescription>
            </div>
            <Badge
              variant="outline"
              className={`gap-1.5 px-2.5 py-1 text-xs font-medium ${
                watcherOnline
                  ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                  : "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
              }`}
            >
              <span
                className={`h-2 w-2 rounded-full ${
                  watcherOnline ? "bg-emerald-500 animate-pulse" : "bg-amber-500"
                }`}
              />
              {watcherOnline ? "Watcher Online" : "Watcher Offline"}
            </Badge>
          </div>
        </CardHeader>
        <CardContent className="space-y-4">
          {/* Primary Toggle + Limits Grid */}
          <div className="grid gap-3 lg:grid-cols-12">
            <div className="flex items-start gap-3 rounded-lg border bg-muted/30 px-3.5 py-3 lg:col-span-5">
              <Checkbox
                id="sim-autonomous-closed-loop"
                className="mt-0.5"
                checked={closedLoopEnabled}
                disabled={isMutating}
                onCheckedChange={(checked) => {
                  void handleToggleClosedLoop(checked === true)
                }}
              />
              <div className="space-y-0.5">
                <Label
                  htmlFor="sim-autonomous-closed-loop"
                  className="cursor-pointer text-sm font-semibold"
                >
                  Autonomous Closed Loop
                </Label>
                <p className="text-xs text-muted-foreground leading-snug">
                  Enables fail-closed error interception and bounded self-repair cycles for
                  this sandbox tenant.
                </p>
              </div>
            </div>

            <div className="flex flex-wrap items-end gap-2.5 lg:col-span-7">
              <div className="w-36 space-y-1">
                <Label htmlFor="sim-closed-loop-minutes" className="text-xs">
                  Time Limit (minutes)
                </Label>
                <Input
                  id="sim-closed-loop-minutes"
                  type="number"
                  min={5}
                  max={240}
                  value={closedLoopMaxMinutes}
                  onChange={(e) => {
                    setClosedLoopMaxMinutes(
                      Math.max(5, Math.min(240, Number(e.target.value) || 5)),
                    )
                    setClosedLoopConfigDirty(true)
                  }}
                />
              </div>

              <div className="w-32 space-y-1">
                <Label htmlFor="sim-closed-loop-cycles" className="text-xs">
                  Cycle Limit
                </Label>
                <Input
                  id="sim-closed-loop-cycles"
                  type="number"
                  min={1}
                  max={20}
                  value={closedLoopMaxCycles}
                  onChange={(e) => {
                    setClosedLoopMaxCycles(
                      Math.max(1, Math.min(20, Number(e.target.value) || 1)),
                    )
                    setClosedLoopConfigDirty(true)
                  }}
                />
              </div>

              <Button
                size="sm"
                variant="outline"
                className="h-9"
                disabled={isMutating || !closedLoopConfigDirty}
                onClick={() => void handleSaveClosedLoopConfig()}
              >
                <Save className="mr-1.5 h-3.5 w-3.5" />
                Save Limits
              </Button>
            </div>
          </div>

          {/* Watcher Offline Instruction Banner */}
          {!watcherOnline && (
            <div
              className={`flex items-start gap-2.5 rounded-lg border px-3 py-2.5 text-xs ${
                closedLoopEnabled
                  ? "border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-200"
                  : "border-border bg-muted/30 text-muted-foreground"
              }`}
            >
              <Terminal className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>
                Watcher is offline. Run{" "}
                <code className="rounded bg-background/80 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-foreground">
                  scripts\start_closed_loop_watcher.ps1
                </code>{" "}
                on your PC to claim and repair incidents automatically.
              </span>
            </div>
          )}

          {/* Auto-Stopped Reason Banner */}
          {!closedLoopEnabled && stopReason && (
            <div
              className={`flex items-start gap-2.5 rounded-lg border px-3 py-2.5 text-xs ${
                stopReason === "incident_failed" || stopReason === "upstream_quota_exhausted"
                  ? "border-destructive/40 bg-destructive/10 text-destructive"
                  : "border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-200"
              }`}
            >
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span>
                Autonomous Closed Loop stopped:{" "}
                <strong className="font-semibold">
                  {formatClosedLoopStopReason(stopReason)}
                </strong>
                . Re-enable the checkbox above to start a fresh bounded run.
              </span>
            </div>
          )}

          {/* Live Budget Readout */}
          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
            <div className="rounded-lg border bg-muted/20 px-3 py-2">
              <p className="text-[11px] text-muted-foreground">Remaining Time</p>
              <p className="mt-0.5 font-mono text-sm font-semibold text-foreground">
                {remainingLabel}
              </p>
            </div>
            <div className="rounded-lg border bg-muted/20 px-3 py-2">
              <p className="text-[11px] text-muted-foreground">Cycles Used</p>
              <p className="mt-0.5 font-mono text-sm font-semibold text-foreground">
                {cyclesUsed} / {maxCycles}
              </p>
            </div>
            <div className="rounded-lg border bg-muted/20 px-3 py-2">
              <p className="text-[11px] text-muted-foreground">Pending / Active</p>
              <p className="mt-0.5 font-mono text-sm font-semibold text-foreground">
                {pendingIncidentsCount}
              </p>
            </div>
            <div className="rounded-lg border bg-muted/20 px-3 py-2">
              <p className="text-[11px] text-muted-foreground">Fixed Incidents</p>
              <p className="mt-0.5 font-mono text-sm font-semibold text-emerald-700 dark:text-emerald-300">
                {fixedIncidentsCount}
              </p>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Persistent Autonomous Fix Log Card */}
      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="flex items-center gap-2 text-base">
                <Wrench className="h-4 w-4 text-indigo-500" />
                Autonomous Fix Log
              </CardTitle>
              <CardDescription>
                Persistent audit trail of detected simulation errors, automated repairs,
                commits, test/audit verdicts, and post-deploy verification (preserved across
                rewinds and resets).
              </CardDescription>
            </div>
            <div className="flex items-center gap-2">
              <Badge variant="outline">{incidents.length} total</Badge>
              <Button
                size="sm"
                variant="outline"
                className="h-7 px-2 text-xs"
                disabled={isLoading}
                onClick={() => void refreshIncidents()}
              >
                <RefreshCw className={`mr-1 h-3 w-3 ${isLoading ? "animate-spin" : ""}`} />
                Refresh
              </Button>
            </div>
          </div>
        </CardHeader>
        <CardContent>
          {incidents.length === 0 ? (
            <div className="rounded-lg border border-dashed py-8 text-center text-sm text-muted-foreground">
              No autonomous repair incidents recorded yet. When Autonomous Closed Loop is
              enabled and a simulation error occurs, each repair cycle will be logged here.
            </div>
          ) : (
            <div className="overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Status</TableHead>
                    <TableHead>Cycle</TableHead>
                    <TableHead>Detected</TableHead>
                    <TableHead>Stage &amp; Error</TableHead>
                    <TableHead>Root Cause &amp; Fix</TableHead>
                    <TableHead>Commit &amp; Files</TableHead>
                    <TableHead>Tests / Audit</TableHead>
                    <TableHead>Verification</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {incidents.map((inc: SimulationRepairIncident) => {
                    const isExpanded = expandedIncidentIds.has(inc.id)
                    const files = Array.isArray(inc.changed_files) ? inc.changed_files : []
                    const shortCommit = inc.commit_hash ? inc.commit_hash.slice(0, 8) : null
                    return (
                      <TableRow key={inc.id} className="align-top">
                        <TableCell>
                          <Badge
                            variant="outline"
                            className={`gap-1 text-[11px] font-semibold ${incidentStatusBadgeClass(inc.status)}`}
                          >
                            {inc.status === "in_progress" && (
                              <Loader2 className="h-3 w-3 animate-spin" />
                            )}
                            {inc.status === "fixed" && (
                              <CheckCircle2 className="h-3 w-3" />
                            )}
                            {inc.status === "failed" && <XCircle className="h-3 w-3" />}
                            {incidentStatusLabel(inc.status)}
                          </Badge>
                        </TableCell>
                        <TableCell className="font-mono text-xs whitespace-nowrap">
                          <div className="font-semibold">#{inc.cycle_number}</div>
                          <div className="text-[10px] text-muted-foreground">ID {inc.id}</div>
                        </TableCell>
                        <TableCell className="font-mono text-xs text-muted-foreground whitespace-nowrap">
                          {formatVirtualTime(inc.created_at, tenantTimezone)}
                        </TableCell>
                        <TableCell className="max-w-[240px]">
                          <div className="space-y-1">
                            <Badge variant="outline" className="font-mono text-[10px]">
                              {inc.stage}
                            </Badge>
                            <p className="text-xs text-foreground break-words">
                              {inc.error_summary}
                            </p>
                          </div>
                        </TableCell>
                        <TableCell className="max-w-[280px]">
                          <div className="space-y-1 text-xs">
                            {inc.root_cause_summary && (
                              <p className="text-muted-foreground break-words">
                                <span className="font-semibold text-foreground">Cause:</span>{" "}
                                {inc.root_cause_summary}
                              </p>
                            )}
                            {inc.fix_summary && (
                              <p className="text-muted-foreground break-words">
                                <span className="font-semibold text-foreground">Fix:</span>{" "}
                                {inc.fix_summary}
                              </p>
                            )}
                            {inc.failure_reason && (
                              <p className="text-destructive break-words">
                                <span className="font-semibold">Failure:</span>{" "}
                                {inc.failure_reason}
                              </p>
                            )}
                            {!inc.root_cause_summary &&
                              !inc.fix_summary &&
                              !inc.failure_reason && (
                                <span className="text-muted-foreground">—</span>
                              )}
                          </div>
                        </TableCell>
                        <TableCell className="max-w-[200px]">
                          <div className="space-y-1 text-xs">
                            {shortCommit ? (
                              <span
                                className="inline-flex items-center gap-1 rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] font-semibold"
                                title={inc.commit_hash ?? undefined}
                              >
                                <GitCommitHorizontal className="h-3 w-3 text-indigo-500" />
                                {shortCommit}
                              </span>
                            ) : (
                              <span className="text-muted-foreground">—</span>
                            )}
                            {files.length > 0 && (
                              <div>
                                <button
                                  type="button"
                                  className="inline-flex items-center gap-1 text-[11px] text-indigo-600 hover:underline dark:text-indigo-400 cursor-pointer"
                                  onClick={() => toggleIncidentDetails(inc.id)}
                                >
                                  <FileCode2 className="h-3 w-3" />
                                  {files.length} {files.length === 1 ? "file" : "files"}
                                  {isExpanded ? (
                                    <ChevronDown className="h-3 w-3" />
                                  ) : (
                                    <ChevronRight className="h-3 w-3" />
                                  )}
                                </button>
                                {isExpanded && (
                                  <ul className="mt-1 space-y-0.5 rounded border bg-muted/40 p-1.5 font-mono text-[10px] text-muted-foreground">
                                    {files.map((file) => (
                                      <li key={file} className="break-all">
                                        {file}
                                      </li>
                                    ))}
                                  </ul>
                                )}
                              </div>
                            )}
                          </div>
                        </TableCell>
                        <TableCell className="max-w-[180px]">
                          <div className="space-y-1 text-xs">
                            {inc.test_summary && (
                              <p className="text-muted-foreground break-words">
                                <span className="font-semibold text-foreground">Tests:</span>{" "}
                                {inc.test_summary}
                              </p>
                            )}
                            {inc.audit_verdict && (
                              <Badge variant="outline" className="font-mono text-[10px]">
                                Audit: {inc.audit_verdict}
                              </Badge>
                            )}
                            {!inc.test_summary && !inc.audit_verdict && (
                              <span className="text-muted-foreground">—</span>
                            )}
                          </div>
                        </TableCell>
                        <TableCell>
                          {inc.verification_status ? (
                            <Badge
                              variant="outline"
                              className={`text-[11px] capitalize ${verificationBadgeClass(inc.verification_status)}`}
                            >
                              {inc.verification_status}
                            </Badge>
                          ) : (
                            <span className="text-xs text-muted-foreground">—</span>
                          )}
                        </TableCell>
                      </TableRow>
                    )
                  })}
                </TableBody>
              </Table>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Checkpoints & Time-Travel Rewind Card */}
      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="flex items-center gap-2 text-base">
                <History className="h-4 w-4 text-indigo-500" />
                Checkpoints &amp; Time-Travel Rewind
              </CardTitle>
              <CardDescription>
                Snapshot full sandbox state at any virtual timestamp, scrub back after a
                bug fix, and optionally replay the exact recorded customer SMS turns.
              </CardDescription>
            </div>
            <div className="flex items-center gap-2">
              <Badge variant="outline">
                {chronologicalCheckpoints.length} / {session.max_checkpoints ?? 20} saved
              </Badge>
              {session.last_checkpoint_virtual_at && (
                <span className="text-[11px] font-mono text-muted-foreground hidden sm:inline">
                  Last: {formatVirtualTime(session.last_checkpoint_virtual_at, tenantTimezone)}
                </span>
              )}
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-4">
          {/* Manual Checkpoint Save + Replay Toggle + Retention Settings */}
          <div className="grid gap-3 lg:grid-cols-12">
            {/* Manual Checkpoint Input */}
            <div className="flex flex-wrap items-end gap-2 lg:col-span-5">
              <div className="min-w-[180px] flex-1 space-y-1">
                <Label htmlFor="sim-checkpoint-label" className="text-xs">
                  Manual Checkpoint Label
                </Label>
                <Input
                  id="sim-checkpoint-label"
                  type="text"
                  maxLength={160}
                  placeholder="Optional label (e.g. Before arrival surge)"
                  value={checkpointLabel}
                  onChange={(e) => setCheckpointLabel(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && !isMutating) {
                      void handleCreateManualCheckpoint()
                    }
                  }}
                />
              </div>
              <Button
                size="sm"
                className="h-9"
                disabled={isMutating}
                onClick={() => void handleCreateManualCheckpoint()}
              >
                <BookmarkPlus className="mr-1.5 h-3.5 w-3.5" />
                Save Checkpoint
              </Button>
            </div>

            {/* Auto-Checkpoint Interval & Max Retention */}
            <div className="flex flex-wrap items-end gap-2 lg:col-span-4">
              <div className="w-28 space-y-1">
                <Label htmlFor="sim-auto-cp-interval" className="text-xs">
                  Auto (sim min)
                </Label>
                <Input
                  id="sim-auto-cp-interval"
                  type="number"
                  min={0}
                  max={240}
                  title="0 disables automatic checkpoints"
                  value={autoCheckpointInterval}
                  onChange={(e) => {
                    setAutoCheckpointInterval(
                      Math.max(0, Math.min(240, Number(e.target.value) || 0)),
                    )
                    setCheckpointConfigDirty(true)
                  }}
                />
              </div>
              <div className="w-24 space-y-1">
                <Label htmlFor="sim-max-checkpoints" className="text-xs">
                  Max Kept
                </Label>
                <Input
                  id="sim-max-checkpoints"
                  type="number"
                  min={1}
                  max={100}
                  value={maxCheckpoints}
                  onChange={(e) => {
                    setMaxCheckpoints(
                      Math.max(1, Math.min(100, Number(e.target.value) || 1)),
                    )
                    setCheckpointConfigDirty(true)
                  }}
                />
              </div>
              <Button
                size="sm"
                variant="outline"
                className="h-9"
                disabled={isMutating || !checkpointConfigDirty}
                onClick={() => void handleSaveCheckpointConfig()}
              >
                <Save className="mr-1.5 h-3.5 w-3.5" />
                Save
              </Button>
            </div>

            {/* Replay Recorded Client Turns Toggle */}
            <div className="flex items-center justify-between gap-2 rounded-lg border bg-muted/30 px-3 py-2 lg:col-span-3">
              <div className="space-y-0.5">
                <Label
                  htmlFor="sim-replay-turns-switch"
                  className="text-xs font-medium cursor-pointer"
                >
                  Replay recorded client turns
                </Label>
                <p className="text-[11px] text-muted-foreground leading-tight">
                  Re-send prior customer SMS verbatim after rewind
                </p>
              </div>
              <Switch
                id="sim-replay-turns-switch"
                checked={replayRecordedTurns}
                disabled={isMutating}
                onCheckedChange={(checked) => void handleToggleReplayTurns(checked)}
              />
            </div>
          </div>

          {/* Visual Horizontal Timeline Track */}
          {chronologicalCheckpoints.length === 0 ? (
            <div className="rounded-lg border border-dashed py-7 text-center text-sm text-muted-foreground">
              No checkpoints saved yet. Save a manual checkpoint or step/run the simulation
              to capture automatic checkpoints.
            </div>
          ) : (
            <div className="space-y-3">
              <div className="rounded-lg border bg-muted/20 px-4 py-3">
                <div className="mb-2 flex items-center justify-between text-[11px] text-muted-foreground">
                  <span className="font-mono">
                    {formatVirtualTime(chronologicalCheckpoints[0].virtual_now, tenantTimezone)}
                  </span>
                  <span className="flex items-center gap-3">
                    <span className="inline-flex items-center gap-1">
                      <span className="h-2 w-2 rounded-full bg-indigo-500" />
                      Manual
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <span className="h-2 w-2 rounded-full bg-slate-500" />
                      Auto
                    </span>
                    <span className="inline-flex items-center gap-1">
                      <span className="h-2 w-2 rounded-full bg-rose-500" />
                      Errors
                    </span>
                  </span>
                  <span className="font-mono font-semibold text-foreground">
                    Now · {formatVirtualTime(session.virtual_now, tenantTimezone)}
                  </span>
                </div>

                <div className="relative flex h-8 items-center">
                  {/* Track line */}
                  <div className="h-1 w-full rounded-full bg-border" />
                  {/* Live "Now" endpoint */}
                  <div
                    className="absolute right-0 top-1/2 h-3.5 w-3.5 -translate-y-1/2 rounded-full border-2 border-emerald-200 bg-emerald-500 shadow-xs"
                    title={`Current virtual clock: ${formatVirtualDateTime(session.virtual_now, tenantTimezone)}`}
                  />
                  {/* Checkpoint markers */}
                  {timelineMarkers.map(({ checkpoint: cp, leftPct }) => {
                    const isSelected = selectedCheckpointId === cp.id
                    return (
                      <button
                        key={cp.id}
                        type="button"
                        style={{ left: `${leftPct}%` }}
                        onClick={() =>
                          setSelectedCheckpointId((prev) => (prev === cp.id ? null : cp.id))
                        }
                        title={`${cp.label} (${checkpointKindLabel(cp.kind)}) · ${formatVirtualDateTime(cp.virtual_now, tenantTimezone)}`}
                        aria-label={`Select checkpoint ${cp.label}`}
                        className={`absolute top-1/2 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 transition-transform cursor-pointer ${checkpointMarkerDotClass(cp)} ${
                          isSelected
                            ? "h-4 w-4 scale-125 ring-2 ring-primary ring-offset-1"
                            : "h-3 w-3 hover:scale-125"
                        }`}
                      />
                    )
                  })}
                </div>
              </div>

              {/* Chronological Checkpoint Markers List */}
              <div className="space-y-2">
                {chronologicalCheckpoints.map((cp) => {
                  const isSelected = selectedCheckpointId === cp.id
                  return (
                    <div
                      key={cp.id}
                      onClick={() => setSelectedCheckpointId(cp.id)}
                      className={`flex flex-wrap items-center justify-between gap-3 rounded-lg border px-3 py-2 text-xs transition-colors cursor-pointer ${
                        isSelected
                          ? "border-primary bg-primary/5"
                          : "border-border bg-card hover:bg-muted/40"
                      }`}
                    >
                      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
                        <Badge
                          variant="outline"
                          className={`text-[10px] font-semibold ${checkpointKindBadgeClass(cp)}`}
                        >
                          {checkpointKindLabel(cp.kind)}
                        </Badge>
                        <span className="font-semibold text-foreground truncate">
                          {cp.label}
                        </span>
                        <span className="font-mono text-[11px] text-muted-foreground">
                          {formatVirtualDateTime(cp.virtual_now, tenantTimezone)}
                        </span>
                      </div>

                      <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
                        <span title="Actors in checkpoint">
                          <strong className="text-foreground">{cp.actors_count}</strong> actors
                        </span>
                        <span>·</span>
                        <span title="Bookings in checkpoint">
                          <strong className="text-foreground">{cp.bookings_count}</strong> bookings
                        </span>
                        <span>·</span>
                        <span title="SMS messages in checkpoint">
                          <strong className="text-foreground">{cp.messages_count}</strong> msgs
                        </span>
                        <span>·</span>
                        <span
                          className={cp.errors_count > 0 ? "text-destructive font-semibold" : ""}
                          title="Errors in checkpoint"
                        >
                          <strong>{cp.errors_count}</strong> errors
                        </span>
                        <span>·</span>
                        <span className="font-mono" title="Compressed snapshot size">
                          {formatCheckpointSize(cp.size_bytes)}
                        </span>
                      </div>

                      <div
                        className="flex items-center gap-1.5"
                        onClick={(e) => e.stopPropagation()}
                      >
                        <Button
                          size="sm"
                          variant="outline"
                          className="h-7 gap-1 px-2 text-xs"
                          disabled={isMutating}
                          onClick={() => setPendingRewindCheckpoint(cp)}
                        >
                          <History className="h-3 w-3" />
                          Rewind Here
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          className="h-7 w-7 p-0 text-muted-foreground hover:text-destructive"
                          disabled={isMutating}
                          aria-label={`Delete checkpoint ${cp.label}`}
                          title="Delete checkpoint"
                          onClick={() => void deleteCheckpoint(cp.id)}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    </div>
                  )
                })}
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Synthetic Client Roster Table */}
      <Card>
        <CardHeader className="pb-3">
          <div className="flex items-center justify-between">
            <div>
              <CardTitle className="text-base">Synthetic Client Roster</CardTitle>
              <CardDescription>
                Active and recent synthetic clients driven through real SMS, booking, and
                arrival pipelines.
              </CardDescription>
            </div>
            <Badge variant="outline">{actors.length} total</Badge>
          </div>
        </CardHeader>
        <CardContent>
          {actors.length === 0 ? (
            <div className="rounded-lg border border-dashed py-8 text-center text-sm text-muted-foreground">
              No synthetic clients spawned yet. Start the simulation or step the virtual
              clock to spawn the first client.
            </div>
          ) : (
            <div className="overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Client</TableHead>
                    <TableHead>Persona</TableHead>
                    <TableHead>Phone</TableHead>
                    <TableHead>Profile</TableHead>
                    <TableHead>Stage</TableHead>
                    <TableHead>Turns</TableHead>
                    <TableHead>Next Action</TableHead>
                    <TableHead className="text-right">Inspect</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {actors.map((actor) => (
                    <TableRow key={actor.id}>
                      <TableCell className="font-medium">{actor.display_name}</TableCell>
                      <TableCell className="font-mono text-xs text-muted-foreground">
                        {actor.persona_key}
                      </TableCell>
                      <TableCell className="font-mono text-xs">{actor.phone}</TableCell>
                      <TableCell>
                        <Badge
                          variant="outline"
                          className={`text-[11px] capitalize ${profileBadgeClass(actor.behavior_profile)}`}
                        >
                          {actor.behavior_profile.replace("_", " ")}
                        </Badge>
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant="outline"
                          className={`text-[11px] capitalize ${stageBadgeClass(actor.stage)}`}
                        >
                          {actor.stage.replace("_", " ")}
                        </Badge>
                      </TableCell>
                      <TableCell className="font-mono text-xs text-muted-foreground">
                        {actor.turn_count}/{actor.max_turns}
                      </TableCell>
                      <TableCell className="font-mono text-xs text-muted-foreground">
                        {formatVirtualTime(actor.next_action_at, tenantTimezone)}
                      </TableCell>
                      <TableCell className="text-right">
                        <div className="flex justify-end gap-1.5">
                          {actor.conversation_id && (
                            <Button asChild size="sm" variant="outline" className="h-7 px-2 text-xs">
                              <Link to={`/admin/sms-assistant?conversation=${actor.conversation_id}`}>
                                <MessageSquareText className="mr-1 h-3 w-3" />
                                SMS
                              </Link>
                            </Button>
                          )}
                          {actor.booking_id && (
                            <Button asChild size="sm" variant="outline" className="h-7 px-2 text-xs">
                              <Link to="/admin/calendar">
                                <CalendarCheck className="mr-1 h-3 w-3" />
                                Booking
                              </Link>
                            </Button>
                          )}
                          {actor.arrival_session_id && (
                            <Button asChild size="sm" variant="outline" className="h-7 px-2 text-xs">
                              <Link
                                to={`/admin/sms-assistant?tab=arrivals&session=${actor.arrival_session_id}`}
                              >
                                <UserCheck className="mr-1 h-3 w-3" />
                                Arrival
                              </Link>
                            </Button>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Live Lifecycle Event & Error Feed */}
      <Card>
        <CardHeader className="pb-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="text-base">Lifecycle Event &amp; Error Feed</CardTitle>
              <CardDescription>
                Real-time audit stream of clock ticks, inbound SMS, AI replies, bookings,
                arrivals, late-monitor alerts, and fail-closed errors.
              </CardDescription>
            </div>
            <Tabs value={eventTab} onValueChange={(v) => setEventTab(v as EventFilterTab)}>
              <TabsList className="h-8">
                <TabsTrigger value="all" className="text-xs">
                  All
                </TabsTrigger>
                <TabsTrigger value="errors" className="text-xs">
                  Errors Only
                </TabsTrigger>
                <TabsTrigger value="bookings" className="text-xs">
                  Bookings
                </TabsTrigger>
                <TabsTrigger value="arrivals" className="text-xs">
                  Arrivals
                </TabsTrigger>
                <TabsTrigger value="late_monitor" className="text-xs">
                  Late Monitor
                </TabsTrigger>
                <TabsTrigger value="sms" className="text-xs">
                  SMS
                </TabsTrigger>
              </TabsList>
            </Tabs>
          </div>
        </CardHeader>
        <CardContent>
          {filteredEvents.length === 0 ? (
            <div className="rounded-lg border border-dashed py-8 text-center text-sm text-muted-foreground">
              No events match this filter yet.
            </div>
          ) : (
            <ScrollArea className="h-[360px] pr-3">
              <div className="space-y-2">
                {filteredEvents.map((ev) => {
                  const hasDetails =
                    ev.details_json && Object.keys(ev.details_json).length > 0
                  const isExpanded = expandedEventIds.has(ev.id)
                  return (
                    <div
                      key={ev.id}
                      className={`rounded-lg border p-2.5 text-xs ${
                        ev.level === "error"
                          ? "border-destructive/40 bg-destructive/5"
                          : "border-border bg-card"
                      }`}
                    >
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-[11px] text-muted-foreground">
                          {formatVirtualTime(ev.virtual_at, tenantTimezone)}
                        </span>
                        <Badge variant={levelBadgeVariant(ev.level)} className="text-[10px] uppercase">
                          {ev.level}
                        </Badge>
                        <Badge variant="outline" className="font-mono text-[10px]">
                          {ev.category}
                        </Badge>
                        <span className="min-w-0 flex-1 font-medium text-foreground">
                          {ev.summary}
                        </span>
                        {hasDetails && (
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-6 px-1.5 text-[11px]"
                            onClick={() => toggleEventDetails(ev.id)}
                          >
                            {isExpanded ? (
                              <ChevronDown className="h-3.5 w-3.5" />
                            ) : (
                              <ChevronRight className="h-3.5 w-3.5" />
                            )}
                            Details
                          </Button>
                        )}
                      </div>
                      {hasDetails && isExpanded && (
                        <pre className="mt-2 overflow-x-auto rounded bg-muted/60 p-2 font-mono text-[11px] text-muted-foreground">
                          {JSON.stringify(ev.details_json, null, 2)}
                        </pre>
                      )}
                    </div>
                  )
                })}
              </div>
            </ScrollArea>
          )}
        </CardContent>
      </Card>

      {/* Rewind Checkpoint Confirmation Dialog */}
      <Dialog
        open={pendingRewindCheckpoint !== null}
        onOpenChange={(open) => {
          if (!open) setPendingRewindCheckpoint(null)
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <History className="h-4 w-4 text-indigo-500" />
              Rewind Simulation to Checkpoint?
            </DialogTitle>
            <DialogDescription>
              {pendingRewindCheckpoint && (
                <>
                  Rewinding will pause the simulation at{" "}
                  <span className="font-mono font-semibold text-foreground">
                    {formatVirtualDateTime(pendingRewindCheckpoint.virtual_now, tenantTimezone)}
                  </span>{" "}
                  and restore all mutable sandbox tables to{" "}
                  <strong className="text-foreground">{pendingRewindCheckpoint.label}</strong>.
                </>
              )}
            </DialogDescription>
          </DialogHeader>
          {pendingRewindCheckpoint && (
            <div className="rounded-md border bg-muted/40 p-3 text-xs text-muted-foreground space-y-1">
              <p>
                Restored state: {pendingRewindCheckpoint.actors_count} actors ·{" "}
                {pendingRewindCheckpoint.bookings_count} bookings ·{" "}
                {pendingRewindCheckpoint.messages_count} messages ·{" "}
                {pendingRewindCheckpoint.errors_count} errors (
                {formatCheckpointSize(pendingRewindCheckpoint.size_bytes)})
              </p>
              <p>
                Deterministic client-turn replay:{" "}
                <strong className="text-foreground">
                  {replayRecordedTurns ? "Enabled (will replay recorded customer SMS)" : "Disabled"}
                </strong>
              </p>
            </div>
          )}
          <DialogFooter>
            <Button
              variant="outline"
              disabled={isMutating}
              onClick={() => setPendingRewindCheckpoint(null)}
            >
              Cancel
            </Button>
            <Button
              disabled={isMutating || !pendingRewindCheckpoint}
              onClick={() => void handleConfirmRewind()}
            >
              <History className="mr-1.5 h-3.5 w-3.5" />
              Confirm Rewind
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Reset Sandbox Confirmation Dialog */}
      <Dialog open={resetDialogOpen} onOpenChange={setResetDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <RotateCcw className="h-4 w-4 text-destructive" />
              Reset Simulation Sandbox?
            </DialogTitle>
            <DialogDescription>
              This will stop the virtual clock, delete all synthetic clients, bookings,
              SMS conversations, arrival sessions, and simulation events in this sandbox
              tenant, and reset the virtual clock to a clean business morning.
            </DialogDescription>
          </DialogHeader>
          <p className="text-xs text-muted-foreground">
            Your cloned services, providers, workdays, SMS prompt profiles, curated
            memories, and reminder rules will be preserved.
          </p>
          <DialogFooter>
            <Button
              variant="outline"
              disabled={isMutating}
              onClick={() => setResetDialogOpen(false)}
            >
              Cancel
            </Button>
            <Button
              variant="destructive"
              disabled={isMutating}
              onClick={() => void handleConfirmReset()}
            >
              Confirm Reset
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
