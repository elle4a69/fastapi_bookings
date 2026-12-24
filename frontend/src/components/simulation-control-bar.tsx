import { useState } from "react"
import {
  AlertTriangle,
  BookmarkPlus,
  CalendarCheck,
  Clock,
  FastForward,
  FlaskConical,
  History,
  Pause,
  Play,
  Square,
  UserCheck,
  Users,
} from "lucide-react"
import { Link, useLocation } from "react-router-dom"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useSimulation } from "@/context/simulation-context"
import {
  formatClosedLoopStopReason,
  formatRemainingSeconds,
  formatVirtualDateTime,
} from "@/lib/simulation-api"

const SPEED_OPTIONS = [1, 5, 15, 30, 60, 120] as const

function statusDotClass(status: string): string {
  switch (status) {
    case "running":
      return "bg-emerald-500 animate-pulse"
    case "paused":
      return "bg-amber-500"
    case "error":
      return "bg-red-500"
    default:
      return "bg-slate-400"
  }
}

function statusLabel(status: string): string {
  switch (status) {
    case "running":
      return "Running"
    case "paused":
      return "Paused"
    case "error":
      return "Error"
    default:
      return "Stopped"
  }
}

export function SimulationControlBar() {
  const {
    isSandbox,
    isMutating,
    tenantTimezone,
    session,
    checkpoints,
    activeActorCount,
    start,
    pause,
    stop,
    step,
    updateConfig,
    createCheckpoint,
    rewindCheckpoint,
  } = useSimulation()
  const { pathname } = useLocation()
  const [rewindDialogOpen, setRewindDialogOpen] = useState(false)

  if (!isSandbox || !session) {
    return null
  }

  const isRunning = session.status === "running"
  const isPaused = session.status === "paused"
  const canStep = !isRunning && !isMutating
  const formattedClock = formatVirtualDateTime(session.virtual_now, tenantTimezone)
  const latestCheckpoint = checkpoints.length > 0 ? checkpoints[0] : null
  const latestCheckpointTime = latestCheckpoint
    ? formatVirtualDateTime(latestCheckpoint.virtual_now, tenantTimezone)
    : ""

  const handleConfirmRewindLast = async () => {
    if (!latestCheckpoint) return
    const ok = await rewindCheckpoint(
      latestCheckpoint.id,
      Boolean(session.replay_recorded_turns),
    )
    if (ok) {
      setRewindDialogOpen(false)
    }
  }

  const currentSpeedValue = String(Math.round(session.speed_multiplier))
  const hasPresetSpeed = SPEED_OPTIONS.some((v) => String(v) === currentSpeedValue)
  const closedLoopEnabled = Boolean(session.autonomous_closed_loop)
  const watcherOnline = Boolean(session.watcher_online)
  const cyclesUsed = session.closed_loop_cycles_used ?? 0
  const maxCycles = session.closed_loop_max_cycles ?? 5
  const remainingLabel =
    session.closed_loop_remaining_seconds != null
      ? formatRemainingSeconds(session.closed_loop_remaining_seconds)
      : `${session.closed_loop_max_minutes ?? 60}m`
  const stopReason = session.closed_loop_stop_reason
  const showStopReasonBadge =
    !closedLoopEnabled && Boolean(stopReason) && stopReason !== "manual_disable"

  return (
    <div
      role="region"
      aria-label="Sandbox simulation controls"
      className="flex flex-wrap items-center justify-between gap-2 border-b border-amber-500/30 bg-gradient-to-r from-amber-500/15 via-indigo-500/10 to-amber-500/15 px-3 py-1.5 text-xs text-foreground shadow-xs"
    >
      {/* Left: Sandbox Pill, Status & Simulated Clock */}
      <div className="flex flex-wrap items-center gap-2.5">
        <Badge
          variant="outline"
          className="border-amber-500/50 bg-amber-500/15 text-amber-700 dark:text-amber-300 font-semibold tracking-wide gap-1.5 px-2 py-0.5"
        >
          <FlaskConical className="h-3 w-3" />
          SANDBOX
        </Badge>

        <span className="inline-flex items-center gap-1.5 font-medium text-muted-foreground">
          <span className={`h-2 w-2 rounded-full ${statusDotClass(session.status)}`} />
          {statusLabel(session.status)}
        </span>

        <div className="inline-flex items-center gap-1.5 rounded-md border border-border/60 bg-background/80 px-2 py-0.5 font-mono text-xs font-semibold text-foreground">
          <Clock className="h-3.5 w-3.5 text-indigo-500" />
          <span>{formattedClock}</span>
        </div>
      </div>

      {/* Center: Playback & Speed Controls */}
      <div className="flex flex-wrap items-center gap-1.5">
        {!isRunning ? (
          <Button
            size="sm"
            variant="default"
            className="h-7 gap-1 px-2.5 text-xs"
            disabled={isMutating}
            onClick={() => void start()}
          >
            <Play className="h-3 w-3" />
            {isPaused ? "Resume" : "Start"}
          </Button>
        ) : (
          <Button
            size="sm"
            variant="secondary"
            className="h-7 gap-1 px-2.5 text-xs"
            disabled={isMutating}
            onClick={() => void pause()}
          >
            <Pause className="h-3 w-3" />
            Pause
          </Button>
        )}

        <Button
          size="sm"
          variant="outline"
          className="h-7 gap-1 px-2 text-xs"
          disabled={isMutating || session.status === "stopped"}
          onClick={() => void stop()}
        >
          <Square className="h-3 w-3" />
          Stop
        </Button>

        <Button
          size="sm"
          variant="outline"
          className="h-7 gap-1 px-2 text-xs"
          disabled={!canStep}
          title={isRunning ? "Pause simulation before stepping" : "Advance virtual clock by 15 minutes"}
          onClick={() => void step(15)}
        >
          <FastForward className="h-3 w-3" />
          +15m
        </Button>

        <Select
          value={currentSpeedValue}
          disabled={isMutating}
          onValueChange={(value) => {
            const numeric = Number(value)
            if (!Number.isNaN(numeric) && numeric >= 1) {
              void updateConfig({ speed_multiplier: numeric })
            }
          }}
        >
          <SelectTrigger className="h-7 w-[76px] bg-background/80 text-xs">
            <SelectValue placeholder="Speed" />
          </SelectTrigger>
          <SelectContent>
            {!hasPresetSpeed && (
              <SelectItem value={currentSpeedValue}>{currentSpeedValue}x</SelectItem>
            )}
            {SPEED_OPTIONS.map((speed) => (
              <SelectItem key={speed} value={String(speed)}>
                {speed}x
              </SelectItem>
            ))}
          </SelectContent>
        </Select>

        <Button
          size="sm"
          variant="outline"
          className="h-7 gap-1 px-2 text-xs"
          disabled={isMutating}
          title="Save a manual checkpoint at the current virtual time"
          onClick={() => void createCheckpoint()}
        >
          <BookmarkPlus className="h-3 w-3 text-indigo-500" />
          <span className="hidden md:inline">Checkpoint</span>
        </Button>

        <Button
          size="sm"
          variant="outline"
          className="h-7 gap-1 px-2 text-xs"
          disabled={isMutating || !latestCheckpoint}
          title={
            latestCheckpoint
              ? `Rewind to "${latestCheckpoint.label}" (${latestCheckpointTime})`
              : "No checkpoints saved yet"
          }
          onClick={() => setRewindDialogOpen(true)}
        >
          <History className="h-3 w-3 text-amber-600 dark:text-amber-400" />
          <span className="hidden md:inline">Rewind Last</span>
        </Button>

        {/* Inline Autonomous Closed-Loop Toggle & Status Pill */}
        <div className="inline-flex items-center gap-1.5 rounded-md border border-border/60 bg-background/80 px-2 py-0.5">
          <Checkbox
            id="sim-bar-auto-fix-loop"
            checked={closedLoopEnabled}
            disabled={isMutating}
            onCheckedChange={(checked) => {
              void updateConfig({ autonomous_closed_loop: checked === true })
            }}
          />
          <label
            htmlFor="sim-bar-auto-fix-loop"
            className="cursor-pointer select-none font-medium text-foreground"
            title="Pause on error, capture pre_error checkpoint, and allow local repair watcher to fix, verify, and rewind automatically"
          >
            Auto-Fix Loop
          </label>
        </div>

        {closedLoopEnabled && (
          <Badge
            variant="outline"
            className={`gap-1.5 px-2 py-0.5 text-[11px] font-medium ${
              watcherOnline
                ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                : "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
            }`}
            title={
              watcherOnline
                ? "Local Windows repair watcher heartbeat is active"
                : "Watcher offline — run scripts\\start_closed_loop_watcher.ps1 on your PC"
            }
          >
            <span
              className={`h-1.5 w-1.5 rounded-full ${
                watcherOnline ? "bg-emerald-500 animate-pulse" : "bg-amber-500"
              }`}
            />
            <span>{watcherOnline ? "Watcher Online" : "Watcher Offline"}</span>
            <span className="opacity-60">·</span>
            <span className="font-mono">
              {remainingLabel} left · {cyclesUsed}/{maxCycles} cycles
            </span>
          </Badge>
        )}

        {showStopReasonBadge && (
          <Badge
            variant="outline"
            className={`gap-1 px-2 py-0.5 text-[11px] font-medium ${
              stopReason === "incident_failed"
                ? "border-destructive/40 bg-destructive/10 text-destructive"
                : "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
            }`}
            title={`Auto-Fix Loop stopped: ${formatClosedLoopStopReason(stopReason)}`}
          >
            <AlertTriangle className="h-3 w-3" />
            <span>Loop Stopped: {formatClosedLoopStopReason(stopReason)}</span>
          </Badge>
        )}
      </div>

      {/* Right: Live Counters & Dashboard Link */}
      <div className="flex flex-wrap items-center gap-2">
        <span
          className="inline-flex items-center gap-1 rounded bg-background/70 px-1.5 py-0.5 text-muted-foreground"
          title="Active synthetic clients"
        >
          <Users className="h-3 w-3 text-indigo-500" />
          <strong className="text-foreground">{activeActorCount}</strong>
          <span className="hidden sm:inline">Clients</span>
        </span>

        <span
          className="inline-flex items-center gap-1 rounded bg-background/70 px-1.5 py-0.5 text-muted-foreground"
          title="Total bookings created"
        >
          <CalendarCheck className="h-3 w-3 text-emerald-500" />
          <strong className="text-foreground">{session.total_bookings_created}</strong>
          <span className="hidden sm:inline">Bookings</span>
        </span>

        <span
          className="inline-flex items-center gap-1 rounded bg-background/70 px-1.5 py-0.5 text-muted-foreground"
          title="Total arrivals completed"
        >
          <UserCheck className="h-3 w-3 text-sky-500" />
          <strong className="text-foreground">{session.total_arrivals_completed}</strong>
          <span className="hidden sm:inline">Arrivals</span>
        </span>

        {session.total_errors > 0 && (
          <Badge variant="destructive" className="gap-1 px-1.5 py-0.5 text-[11px]">
            <AlertTriangle className="h-3 w-3" />
            {session.total_errors} {session.total_errors === 1 ? "Error" : "Errors"}
          </Badge>
        )}

        {pathname !== "/admin/simulation-harness" && (
          <Button asChild size="sm" variant="outline" className="h-7 px-2.5 text-xs">
            <Link to="/admin/simulation-harness">Harness</Link>
          </Button>
        )}
      </div>

      {/* Confirm Rewind Last Checkpoint Dialog */}
      <Dialog open={rewindDialogOpen} onOpenChange={setRewindDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <History className="h-4 w-4 text-amber-600 dark:text-amber-400" />
              Rewind to Latest Checkpoint?
            </DialogTitle>
            <DialogDescription>
              {latestCheckpoint ? (
                <>
                  Restore sandbox state to{" "}
                  <strong className="text-foreground">{latestCheckpoint.label}</strong> at{" "}
                  <span className="font-mono">{latestCheckpointTime}</span>. The simulation
                  will pause at that exact virtual timestamp.
                </>
              ) : (
                "No checkpoint available to rewind."
              )}
            </DialogDescription>
          </DialogHeader>
          {latestCheckpoint && (
            <div className="rounded-md border bg-muted/40 p-2.5 text-xs text-muted-foreground space-y-1">
              <p>
                Snapshot counts: {latestCheckpoint.actors_count} actors ·{" "}
                {latestCheckpoint.bookings_count} bookings ·{" "}
                {latestCheckpoint.messages_count} messages · {latestCheckpoint.errors_count}{" "}
                errors
              </p>
              <p>
                Deterministic client-turn replay:{" "}
                <strong className="text-foreground">
                  {session.replay_recorded_turns ? "Enabled" : "Disabled"}
                </strong>
              </p>
            </div>
          )}
          <DialogFooter>
            <Button
              variant="outline"
              disabled={isMutating}
              onClick={() => setRewindDialogOpen(false)}
            >
              Cancel
            </Button>
            <Button
              disabled={isMutating || !latestCheckpoint}
              onClick={() => void handleConfirmRewindLast()}
            >
              <History className="mr-1.5 h-3.5 w-3.5" />
              Confirm Rewind
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
