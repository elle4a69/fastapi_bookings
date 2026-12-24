import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react"
import { toast } from "sonner"

import { useAuth } from "@/context/auth-context"
import { ApiError, getAdminAccessToken } from "@/lib/api"
import {
  createSimulationCheckpoint,
  deleteSimulationCheckpoint,
  getSimulationState,
  listSimulationCheckpoints,
  listSimulationIncidents,
  pauseSimulation,
  resetSimulation,
  rewindSimulationCheckpoint,
  startSimulation,
  stepSimulation,
  stopSimulation,
  TERMINAL_ACTOR_STAGES,
  updateSimulationConfig,
  type SimulationActor,
  type SimulationCheckpoint,
  type SimulationConfigPatchRequest,
  type SimulationEvent,
  type SimulationRepairIncident,
  type SimulationResetRequest,
  type SimulationSession,
  type SimulationStartRequest,
  type SimulationStateQuery,
  type SimulationStateResponse,
} from "@/lib/simulation-api"

export interface SimulationContextValue {
  isSandbox: boolean
  isLoaded: boolean
  isLoading: boolean
  isMutating: boolean
  error: string | null
  tenantTimezone: string
  session: SimulationSession | null
  actors: SimulationActor[]
  events: SimulationEvent[]
  checkpoints: SimulationCheckpoint[]
  incidents: SimulationRepairIncident[]
  activeActorCount: number
  refresh: (query?: SimulationStateQuery) => Promise<void>
  refreshIncidents: (limit?: number) => Promise<void>
  start: (payload?: SimulationStartRequest) => Promise<boolean>
  pause: () => Promise<boolean>
  stop: () => Promise<boolean>
  step: (minutes: number) => Promise<boolean>
  updateConfig: (payload: SimulationConfigPatchRequest) => Promise<boolean>
  reset: (payload?: SimulationResetRequest) => Promise<boolean>
  createCheckpoint: (label?: string) => Promise<SimulationCheckpoint | null>
  rewindCheckpoint: (checkpointId: number, replayRecordedTurns: boolean) => Promise<boolean>
  deleteCheckpoint: (checkpointId: number) => Promise<boolean>
}

const DEFAULT_CONTEXT_VALUE: SimulationContextValue = {
  isSandbox: false,
  isLoaded: false,
  isLoading: false,
  isMutating: false,
  error: null,
  tenantTimezone: "UTC",
  session: null,
  actors: [],
  events: [],
  checkpoints: [],
  incidents: [],
  activeActorCount: 0,
  refresh: async () => {},
  refreshIncidents: async () => {},
  start: async () => false,
  pause: async () => false,
  stop: async () => false,
  step: async () => false,
  updateConfig: async () => false,
  reset: async () => false,
  createCheckpoint: async () => null,
  rewindCheckpoint: async () => false,
  deleteCheckpoint: async () => false,
}

const SimulationContext = createContext<SimulationContextValue>(DEFAULT_CONTEXT_VALUE)

function extractErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    if (err.status === 409) {
      return (
        err.data?.detail ||
        err.data?.error?.message ||
        "A simulation tick is currently in flight. Pause the simulation or wait a moment and try again."
      )
    }
    if (err.status === 413) {
      return (
        err.data?.detail ||
        err.data?.error?.message ||
        "Checkpoint snapshot exceeds the maximum allowed size cap."
      )
    }
    return err.data?.detail || err.data?.error?.message || err.message || fallback
  }
  if (err instanceof Error && err.message) {
    return err.message
  }
  return fallback
}

export function SimulationProvider({ children }: { children: React.ReactNode }) {
  const { user, isLoading: authLoading } = useAuth()
  const [isSandbox, setIsSandbox] = useState<boolean>(false)
  const [isLoaded, setIsLoaded] = useState<boolean>(false)
  const [isLoading, setIsLoading] = useState<boolean>(false)
  const [isMutating, setIsMutating] = useState<boolean>(false)
  const [error, setError] = useState<string | null>(null)
  const [tenantTimezone, setTenantTimezone] = useState<string>("UTC")
  const [session, setSession] = useState<SimulationSession | null>(null)
  const [actors, setActors] = useState<SimulationActor[]>([])
  const [events, setEvents] = useState<SimulationEvent[]>([])
  const [checkpoints, setCheckpoints] = useState<SimulationCheckpoint[]>([])
  const [incidents, setIncidents] = useState<SimulationRepairIncident[]>([])

  const inFlightRef = useRef<boolean>(false)
  const mountedRef = useRef<boolean>(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const applyState = useCallback((data: SimulationStateResponse) => {
    if (!mountedRef.current) return
    const sandboxFlag = Boolean(data?.is_sandbox)
    setIsSandbox(sandboxFlag)
    setTenantTimezone(data?.tenant_timezone || "UTC")
    setSession(sandboxFlag ? (data.session ?? null) : null)
    setActors(sandboxFlag && Array.isArray(data.actors) ? data.actors : [])
    setEvents(sandboxFlag && Array.isArray(data.events) ? data.events : [])
    if (!sandboxFlag) {
      setCheckpoints([])
      setIncidents([])
    }
    setError(null)
    setIsLoaded(true)
  }, [])

  const hydrateCheckpoints = useCallback(async () => {
    const res = await listSimulationCheckpoints()
    if (!mountedRef.current) return
    setCheckpoints(Array.isArray(res?.checkpoints) ? res.checkpoints : [])
  }, [])

  const hydrateIncidents = useCallback(async (limit = 50) => {
    const res = await listSimulationIncidents(limit)
    if (!mountedRef.current) return
    setIncidents(Array.isArray(res?.incidents) ? res.incidents : [])
  }, [])

  const refreshIncidents = useCallback(
    async (limit = 50) => {
      if (!isSandbox || !getAdminAccessToken()) return
      try {
        await hydrateIncidents(limit)
      } catch (err) {
        if (!mountedRef.current) return
        const msg = extractErrorMessage(err, "Failed to load repair incidents")
        setError(msg)
      }
    },
    [isSandbox, hydrateIncidents],
  )

  const refresh = useCallback(
    async (query?: SimulationStateQuery) => {
      if (inFlightRef.current) return
      const token = getAdminAccessToken()
      if (!token) {
        setIsSandbox(false)
        setCheckpoints([])
        setIncidents([])
        setIsLoaded(true)
        return
      }
      inFlightRef.current = true
      try {
        setIsLoading(true)
        const data = await getSimulationState(query)
        applyState(data)
        // Strictly zero checkpoint/incident API calls on non-sandbox tenants
        if (Boolean(data?.is_sandbox)) {
          await Promise.all([hydrateCheckpoints(), hydrateIncidents()])
        }
      } catch (err) {
        if (!mountedRef.current) return
        const msg = extractErrorMessage(err, "Failed to load simulation state")
        setError(msg)
        setIsLoaded(true)
      } finally {
        inFlightRef.current = false
        if (mountedRef.current) {
          setIsLoading(false)
        }
      }
    },
    [applyState, hydrateCheckpoints, hydrateIncidents],
  )

  // Initial probe once authenticated admin session is ready
  useEffect(() => {
    if (authLoading) return
    if (!user && !getAdminAccessToken()) {
      setIsSandbox(false)
      setSession(null)
      setActors([])
      setEvents([])
      setCheckpoints([])
      setIncidents([])
      setIsLoaded(true)
      return
    }
    void refresh()
  }, [authLoading, user, refresh])

  // Poll ONLY when is_sandbox === true; zero polling on production tenants
  useEffect(() => {
    if (!isSandbox) return
    const intervalMs = session?.status === "running" ? 2500 : 10000
    const timer = window.setInterval(() => {
      if (document.visibilityState === "hidden") return
      void refresh()
    }, intervalMs)
    return () => {
      window.clearInterval(timer)
    }
  }, [isSandbox, session?.status, refresh])

  const runMutation = useCallback(
    async (
      action: () => Promise<SimulationStateResponse>,
      errorFallback: string,
      successMessage?: string,
      refreshCheckpointsAfter = false,
    ): Promise<boolean> => {
      setIsMutating(true)
      try {
        const data = await action()
        applyState(data)
        if (refreshCheckpointsAfter && Boolean(data?.is_sandbox)) {
          await Promise.all([hydrateCheckpoints(), hydrateIncidents()])
        }
        if (successMessage) {
          toast.success(successMessage)
        }
        return true
      } catch (err) {
        const msg = extractErrorMessage(err, errorFallback)
        setError(msg)
        toast.error(msg)
        return false
      } finally {
        if (mountedRef.current) {
          setIsMutating(false)
        }
      }
    },
    [applyState, hydrateCheckpoints, hydrateIncidents],
  )

  const start = useCallback(
    (payload?: SimulationStartRequest) =>
      runMutation(
        () => startSimulation(payload),
        "Failed to start simulation",
        "Simulation running",
      ),
    [runMutation],
  )

  const pause = useCallback(
    () =>
      runMutation(
        () => pauseSimulation(),
        "Failed to pause simulation",
        "Simulation paused",
      ),
    [runMutation],
  )

  const stop = useCallback(
    () =>
      runMutation(
        () => stopSimulation(),
        "Failed to stop simulation",
        "Simulation stopped",
      ),
    [runMutation],
  )

  const step = useCallback(
    (minutes: number) =>
      runMutation(
        () => stepSimulation(minutes),
        `Failed to advance simulation by +${minutes}m`,
        `Advanced virtual clock by +${minutes}m`,
        true,
      ),
    [runMutation],
  )

  const updateConfig = useCallback(
    (payload: SimulationConfigPatchRequest) =>
      runMutation(
        () => updateSimulationConfig(payload),
        "Failed to update simulation configuration",
        "Simulation configuration updated",
      ),
    [runMutation],
  )

  const reset = useCallback(
    (payload?: SimulationResetRequest) =>
      runMutation(
        () => resetSimulation(payload),
        "Failed to reset simulation sandbox",
        "Sandbox reset to a clean morning",
        true,
      ),
    [runMutation],
  )

  const createCheckpoint = useCallback(
    async (label?: string): Promise<SimulationCheckpoint | null> => {
      setIsMutating(true)
      try {
        const created = await createSimulationCheckpoint(label)
        await hydrateCheckpoints()
        toast.success(`Saved checkpoint "${created.label}"`)
        return created
      } catch (err) {
        const msg = extractErrorMessage(err, "Failed to save checkpoint")
        setError(msg)
        toast.error(msg)
        return null
      } finally {
        if (mountedRef.current) {
          setIsMutating(false)
        }
      }
    },
    [hydrateCheckpoints],
  )

  const rewindCheckpoint = useCallback(
    async (checkpointId: number, replayRecordedTurns: boolean): Promise<boolean> => {
      const target = checkpoints.find((cp) => cp.id === checkpointId)
      const labelText = target ? `"${target.label}"` : `#${checkpointId}`
      return runMutation(
        () => rewindSimulationCheckpoint(checkpointId, replayRecordedTurns),
        "Failed to rewind to checkpoint",
        `Rewound to ${labelText} (paused)${replayRecordedTurns ? " · Replay enabled" : ""}`,
        true,
      )
    },
    [checkpoints, runMutation],
  )

  const deleteCheckpoint = useCallback(
    async (checkpointId: number): Promise<boolean> => {
      setIsMutating(true)
      try {
        await deleteSimulationCheckpoint(checkpointId)
        if (mountedRef.current) {
          setCheckpoints((prev) => prev.filter((cp) => cp.id !== checkpointId))
        }
        toast.success("Checkpoint deleted")
        return true
      } catch (err) {
        const msg = extractErrorMessage(err, "Failed to delete checkpoint")
        setError(msg)
        toast.error(msg)
        return false
      } finally {
        if (mountedRef.current) {
          setIsMutating(false)
        }
      }
    },
    [],
  )

  const activeActorCount = useMemo(
    () => actors.filter((actor) => !TERMINAL_ACTOR_STAGES.has(actor.stage)).length,
    [actors],
  )

  const value = useMemo<SimulationContextValue>(
    () => ({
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
    }),
    [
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
    ],
  )

  return (
    <SimulationContext.Provider value={value}>
      {children}
    </SimulationContext.Provider>
  )
}

export function useSimulation(): SimulationContextValue {
  return useContext(SimulationContext)
}
