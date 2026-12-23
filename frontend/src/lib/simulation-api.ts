import { apiClient } from "@/lib/api"

export type SimulationStatus = "stopped" | "running" | "paused" | "error"

export type BehaviorProfile =
  | "on_time"
  | "late"
  | "very_late"
  | "cancel"
  | "reschedule"
  | "inquiry_only"

export type ActorStage =
  | "inquiring"
  | "booking_confirmed"
  | "reminded"
  | "en_route"
  | "arrived"
  | "completed"
  | "cancelled"
  | "no_show"
  | "abandoned"

export type SimulationEventLevel = "info" | "warn" | "error"

export type SimulationEventCategory =
  | "clock"
  | "inbound_sms"
  | "ai_reply"
  | "booking"
  | "reminder"
  | "arrival"
  | "late_monitor"
  | "error"

export type SimulationCheckpointKind = "auto" | "manual" | "pre_error"

export interface BehaviorWeights {
  on_time: number
  late: number
  very_late: number
  cancel: number
  reschedule: number
  inquiry_only: number
}

export const DEFAULT_BEHAVIOR_WEIGHTS: BehaviorWeights = {
  on_time: 45,
  late: 20,
  very_late: 10,
  cancel: 10,
  reschedule: 10,
  inquiry_only: 5,
}

export interface SimulationSession {
  id: number
  tenant_id: number
  status: SimulationStatus
  virtual_now: string
  speed_multiplier: number
  spawn_interval_sim_minutes: number
  max_concurrent_clients: number
  behavior_weights: BehaviorWeights
  next_spawn_at: string | null
  last_tick_at: string | null
  last_error: string | null
  total_ticks: number
  total_clients_spawned: number
  total_bookings_created: number
  total_arrivals_completed: number
  total_errors: number
  run_epoch: number
  seed_value: number | null
  replay_recorded_turns: boolean
  auto_checkpoint_interval_sim_minutes: number
  max_checkpoints: number
  last_checkpoint_virtual_at: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface SimulationCheckpoint {
  id: number
  tenant_id?: number
  session_id?: number
  label: string
  kind: SimulationCheckpointKind | string
  virtual_now: string
  run_epoch: number
  actors_count: number
  bookings_count: number
  messages_count: number
  errors_count: number
  size_bytes: number
  created_at: string
}

export interface SimulationCheckpointListResponse {
  checkpoints: SimulationCheckpoint[]
}

export interface SimulationCheckpointCreateRequest {
  label?: string
}

export interface SimulationCheckpointRewindRequest {
  replay_recorded_turns: boolean
}

export interface SimulationActor {
  id: number
  tenant_id?: number
  session_id?: number
  persona_key: string
  display_name: string
  phone: string
  behavior_profile: BehaviorProfile | string
  stage: ActorStage | string
  conversation_id: number | null
  booking_id: number | null
  arrival_session_id: number | null
  next_action_at: string | null
  turn_count: number
  max_turns: number
  last_processed_outbound_msg_id?: number | null
  metadata_json?: Record<string, unknown> | null
  created_at?: string | null
  updated_at?: string | null
}

export interface SimulationEvent {
  id: number
  tenant_id?: number
  session_id?: number
  actor_id: number | null
  virtual_at: string
  wall_at: string
  level: SimulationEventLevel | string
  category: SimulationEventCategory | string
  summary: string
  details_json: Record<string, unknown> | null
}

export interface SimulationStateResponse {
  is_sandbox: boolean
  tenant_timezone?: string | null
  session: SimulationSession | null
  actors: SimulationActor[]
  events: SimulationEvent[]
}

export interface SimulationStateQuery {
  level?: string
  category?: string
  limit?: number
}

export interface SimulationStartRequest {
  start_time?: string
  speed_multiplier?: number
  spawn_interval_sim_minutes?: number
  max_concurrent_clients?: number
  behavior_weights?: Partial<BehaviorWeights>
}

export interface SimulationStepRequest {
  minutes: number
}

export interface SimulationConfigPatchRequest {
  speed_multiplier?: number
  spawn_interval_sim_minutes?: number
  max_concurrent_clients?: number
  behavior_weights?: Partial<BehaviorWeights>
  replay_recorded_turns?: boolean
  auto_checkpoint_interval_sim_minutes?: number
  max_checkpoints?: number
}

export interface SimulationResetRequest {
  start_time?: string
}

export const TERMINAL_ACTOR_STAGES = new Set<string>([
  "completed",
  "cancelled",
  "no_show",
  "abandoned",
])

export async function getSimulationState(
  query?: SimulationStateQuery,
): Promise<SimulationStateResponse> {
  const params = new URLSearchParams()
  if (query?.level) params.set("level", query.level)
  if (query?.category) params.set("category", query.category)
  if (typeof query?.limit === "number") params.set("limit", String(query.limit))
  const qs = params.toString()
  return apiClient.get<SimulationStateResponse>(
    `/api/admin/simulation/state${qs ? `?${qs}` : ""}`,
  )
}

export async function startSimulation(
  payload?: SimulationStartRequest,
): Promise<SimulationStateResponse> {
  return apiClient.post<SimulationStateResponse>(
    "/api/admin/simulation/start",
    payload ?? {},
  )
}

export async function pauseSimulation(): Promise<SimulationStateResponse> {
  return apiClient.post<SimulationStateResponse>("/api/admin/simulation/pause", {})
}

export async function stopSimulation(): Promise<SimulationStateResponse> {
  return apiClient.post<SimulationStateResponse>("/api/admin/simulation/stop", {})
}

export async function stepSimulation(
  minutes: number,
): Promise<SimulationStateResponse> {
  const payload: SimulationStepRequest = { minutes }
  return apiClient.post<SimulationStateResponse>("/api/admin/simulation/step", payload)
}

export async function updateSimulationConfig(
  payload: SimulationConfigPatchRequest,
): Promise<SimulationStateResponse> {
  return apiClient.patch<SimulationStateResponse>(
    "/api/admin/simulation/config",
    payload,
  )
}

export async function resetSimulation(
  payload?: SimulationResetRequest,
): Promise<SimulationStateResponse> {
  return apiClient.post<SimulationStateResponse>(
    "/api/admin/simulation/reset",
    payload ?? {},
  )
}

export async function listSimulationCheckpoints(): Promise<SimulationCheckpointListResponse> {
  return apiClient.get<SimulationCheckpointListResponse>(
    "/api/admin/simulation/checkpoints",
  )
}

export async function createSimulationCheckpoint(
  label?: string,
): Promise<SimulationCheckpoint> {
  const trimmed = label?.trim()
  const payload: SimulationCheckpointCreateRequest = trimmed ? { label: trimmed } : {}
  return apiClient.post<SimulationCheckpoint>(
    "/api/admin/simulation/checkpoints",
    payload,
  )
}

export async function rewindSimulationCheckpoint(
  checkpointId: number,
  replayRecordedTurns = false,
): Promise<SimulationStateResponse> {
  const payload: SimulationCheckpointRewindRequest = {
    replay_recorded_turns: replayRecordedTurns,
  }
  return apiClient.post<SimulationStateResponse>(
    `/api/admin/simulation/checkpoints/${checkpointId}/rewind`,
    payload,
  )
}

export async function deleteSimulationCheckpoint(checkpointId: number): Promise<void> {
  await apiClient.delete<void>(`/api/admin/simulation/checkpoints/${checkpointId}`)
}

export function formatCheckpointSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B"
  if (bytes < 1024) return `${bytes} B`
  const kb = bytes / 1024
  if (kb < 1024) return `${kb.toFixed(1)} KB`
  return `${(kb / 1024).toFixed(2)} MB`
}

export function formatVirtualDateTime(
  iso: string | null | undefined,
  timezone?: string | null,
): string {
  if (!iso) return "—"
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const tz = timezone?.trim() || "UTC"
  try {
    return new Intl.DateTimeFormat("en-AU", {
      timeZone: tz,
      weekday: "short",
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
      timeZoneName: "short",
    }).format(date)
  } catch {
    return new Intl.DateTimeFormat("en-AU", {
      timeZone: "UTC",
      weekday: "short",
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
      timeZoneName: "short",
    }).format(date)
  }
}

export function formatVirtualTime(
  iso: string | null | undefined,
  timezone?: string | null,
): string {
  if (!iso) return "—"
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const tz = timezone?.trim() || "UTC"
  try {
    return new Intl.DateTimeFormat("en-AU", {
      timeZone: tz,
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: true,
    }).format(date)
  } catch {
    return new Intl.DateTimeFormat("en-AU", {
      timeZone: "UTC",
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: true,
    }).format(date)
  }
}
