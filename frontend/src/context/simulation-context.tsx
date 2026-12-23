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
  getSimulationState,
  pauseSimulation,
  resetSimulation,
  startSimulation,
  stepSimulation,
  stopSimulation,
  TERMINAL_ACTOR_STAGES,
  updateSimulationConfig,
  type SimulationActor,
  type SimulationConfigPatchRequest,
  type SimulationEvent,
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
  activeActorCount: number
  refresh: (query?: SimulationStateQuery) => Promise<void>
  start: (payload?: SimulationStartRequest) => Promise<boolean>
  pause: () => Promise<boolean>
  stop: () => Promise<boolean>
  step: (minutes: number) => Promise<boolean>
  updateConfig: (payload: SimulationConfigPatchRequest) => Promise<boolean>
  reset: (payload?: SimulationResetRequest) => Promise<boolean>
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
  activeActorCount: 0,
  refresh: async () => {},
  start: async () => false,
  pause: async () => false,
  stop: async () => false,
  step: async () => false,
  updateConfig: async () => false,
  reset: async () => false,
}

const SimulationContext = createContext<SimulationContextValue>(DEFAULT_CONTEXT_VALUE)

function extractErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof ApiError) {
    if (err.status === 409) {
      return (
        err.data?.detail ||
        err.data?.error?.message ||
        "A simulation tick is already in flight or the runner is active. Pause first or try again shortly."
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
    setError(null)
    setIsLoaded(true)
  }, [])

  const refresh = useCallback(
    async (query?: SimulationStateQuery) => {
      if (inFlightRef.current) return
      const token = getAdminAccessToken()
      if (!token) {
        setIsSandbox(false)
        setIsLoaded(true)
        return
      }
      inFlightRef.current = true
      try {
        setIsLoading(true)
        const data = await getSimulationState(query)
        applyState(data)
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
    [applyState],
  )

  // Initial probe once authenticated admin session is ready
  useEffect(() => {
    if (authLoading) return
    if (!user && !getAdminAccessToken()) {
      setIsSandbox(false)
      setSession(null)
      setActors([])
      setEvents([])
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
    ): Promise<boolean> => {
      setIsMutating(true)
      try {
        const data = await action()
        applyState(data)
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
    [applyState],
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
      ),
    [runMutation],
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
      activeActorCount,
      refresh,
      start,
      pause,
      stop,
      step,
      updateConfig,
      reset,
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
      activeActorCount,
      refresh,
      start,
      pause,
      stop,
      step,
      updateConfig,
      reset,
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
