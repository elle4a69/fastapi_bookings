import {
  AlertTriangle,
  CalendarCheck,
  Clock,
  FastForward,
  FlaskConical,
  Pause,
  Play,
  Square,
  UserCheck,
  Users,
} from "lucide-react"
import { Link, useLocation } from "react-router-dom"

import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useSimulation } from "@/context/simulation-context"
import { formatVirtualDateTime } from "@/lib/simulation-api"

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
    activeActorCount,
    start,
    pause,
    stop,
    step,
    updateConfig,
  } = useSimulation()
  const { pathname } = useLocation()

  if (!isSandbox || !session) {
    return null
  }

  const isRunning = session.status === "running"
  const isPaused = session.status === "paused"
  const canStep = !isRunning && !isMutating
  const formattedClock = formatVirtualDateTime(session.virtual_now, tenantTimezone)

  const currentSpeedValue = String(Math.round(session.speed_multiplier))
  const hasPresetSpeed = SPEED_OPTIONS.some((v) => String(v) === currentSpeedValue)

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
    </div>
  )
}
