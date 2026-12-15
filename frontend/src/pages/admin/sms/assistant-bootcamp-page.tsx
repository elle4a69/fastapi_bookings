import { useState, useEffect, useRef, useCallback, useMemo } from "react";
import { useNavigate } from "react-router-dom";
import {
  Bot,
  Play,
  Pause,
  Square,
  RotateCcw,
  Sliders,
  Settings,
  AlertTriangle,
  Users,
  Save,
  Undo2,
} from "lucide-react";
import { toast } from "sonner";
import { apiClient } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Sheet, SheetContent, SheetHeader, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import BootcampSettingsTab, {
  type BootcampStyleProfile,
  DEFAULT_STYLE_PROFILE,
} from "./bootcamp-settings-tab";
import { AssistantThreadPanel, type ThreadMessage } from "./assistant-thread-panel";

export interface PersonaDefinition {
  id: string;
  name: string;
  category: string;
  badgeClass: string;
  description: string;
}

const CATEGORY_BADGE_CLASSES: Record<string, string> = {
  difficult: "bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30",
  sarcasm: "bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30",
  direct: "bg-slate-500/15 text-slate-700 dark:text-slate-300 border-slate-500/30",
  friendly: "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30",
  uncertainty: "bg-orange-500/15 text-orange-700 dark:text-orange-300 border-orange-500/30",
  chatty: "bg-blue-500/15 text-blue-700 dark:text-blue-300 border-blue-500/30",
  pricing: "bg-yellow-500/15 text-yellow-800 dark:text-yellow-300 border-yellow-500/30",
  questions: "bg-teal-500/15 text-teal-700 dark:text-teal-300 border-teal-500/30",
  privacy: "bg-indigo-500/15 text-indigo-700 dark:text-indigo-300 border-indigo-500/30",
  boundaries: "bg-red-500/15 text-red-700 dark:text-red-300 border-red-500/30",
};

function getCategoryBadgeClass(category: string): string {
  const key = (category || "").trim().toLowerCase();
  return (
    CATEGORY_BADGE_CLASSES[key] ||
    "bg-slate-500/15 text-slate-700 dark:text-slate-300 border-slate-500/30"
  );
}

function extractErrorMessage(err: any, fallback: string): string {
  return (
    err?.response?.data?.detail ||
    err?.data?.detail ||
    err?.detail ||
    err?.message ||
    fallback
  );
}

export interface BootcampMessage {
  id: string;
  sender: "customer" | "tori" | "staff";
  authorName: string;
  text: string;
  timestamp: string;
  status?: "draft" | "queued" | "sent" | "delivered" | "received" | "discarded";
}

export interface BootcampConversation {
  id: string;
  personaId: string;
  personaName: string;
  scenarioId?: string;
  currentTurn: number;
  maxTurns: number;
  status: "idle" | "running" | "paused" | "completed" | "stopped" | "failed" | "needs_handoff";
  needsHandoff: boolean;
  handoffReason?: string;
  messages: BootcampMessage[];
  isPinned?: boolean;
  isBlocked?: boolean;
}

export interface BootcampScenarioItem {
  id: string;
  pack?: string;
  title: string;
  description: string;
  objective?: string;
  initialPrompt?: string;
  initial_prompt?: string;
  expectedOutcome?: string;
  expected_outcome?: string;
}

export interface BootcampScenarioPack {
  id: string;
  title: string;
  description: string;
  scenarios: BootcampScenarioItem[];
}

export type RunStatus = "idle" | "running" | "paused" | "stopped" | "completed" | "failed";

interface AssistantBootcampPageProps {
  onNavigate?: (tabId: string) => void;
}

export default function AssistantBootcampPage({ onNavigate: _onNavigate }: AssistantBootcampPageProps) {
  const navigate = useNavigate();
  // Run & Catalog State (populated strictly from live backend APIs)
  const [personas, setPersonas] = useState<PersonaDefinition[]>([]);
  const [runStatus, setRunStatus] = useState<RunStatus>("idle");
  const [selectedPersonaIds, setSelectedPersonaIds] = useState<string[]>([]);
  const [activeConversationId, setActiveConversationId] = useState<string | null>(null);
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [providers, setProviders] = useState<{ id: number; name: string }[]>([]);
  const [selectedProviderId, setSelectedProviderId] = useState<number | null>(null);
  const [turns, setTurns] = useState<number>(5);
  const [notice, setNotice] = useState<{ type: "info" | "error"; text: string } | null>(null);

  // Master Spec 37: Autonomy Level State (1 = Review Every Turn, 2 = Semi-Autonomous, 3 = Full Sim)
  const [autonomyLevel, setAutonomyLevel] = useState<1 | 2 | 3>(2);

  // Master Spec 33, 34: Scenario Packs State
  const [scenarioPacks, setScenarioPacks] = useState<BootcampScenarioPack[]>([]);
  const [selectedScenarios, setSelectedScenarios] = useState<string[]>([]);

  // Conversations Map (populated strictly from live backend runs)
  const [conversations, setConversations] = useState<Record<string, BootcampConversation>>({});

  // Style Laboratory Sliders (0 - 5)
  const [styleProfile, setStyleProfile] = useState<BootcampStyleProfile>(DEFAULT_STYLE_PROFILE);
  const [previousProfile, setPreviousProfile] = useState<BootcampStyleProfile | null>(null);
  const [canUndo, setCanUndo] = useState(false);

  // Settings sheet open state
  const [settingsSheetOpen, setSettingsSheetOpen] = useState(false);

  // Polling ref for live backend simulation runs
  const pollingRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // Helper to get active conversation
  const activeConversation = useMemo(() => {
    if (activeConversationId && conversations[activeConversationId]) {
      return conversations[activeConversationId];
    }
    const all = Object.values(conversations);
    return all.length > 0 ? all[0] : null;
  }, [activeConversationId, conversations]);

  // Map backend conversation format to frontend BootcampConversation
  const mapBackendConversation = useCallback(
    (c: any, prevConv?: BootcampConversation): BootcampConversation => {
      const personaId = c.persona_id || c.personaId;
      const persona = personas.find((p) => p.id === personaId);
      const personaName = c.persona_name || c.personaName || persona?.name || personaId;
      const msgs: BootcampMessage[] = (c.messages || []).map((m: any) => {
        const isCustomer = m.role === "persona" || m.sender === "customer" || m.sender === "persona";
        const isTori = m.role === "tori" || m.sender === "tori";
        return {
          id: String(m.id || Math.random()),
          sender: isCustomer ? "customer" : isTori ? "tori" : "staff",
          authorName: isCustomer ? personaName : isTori ? "Tori" : "Staff",
          text: m.text || "",
          timestamp:
            m.createdAt || m.created_at
              ? new Date(m.createdAt || m.created_at).toLocaleTimeString([], {
                  hour: "2-digit",
                  minute: "2-digit",
                })
              : new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }),
          status: m.status || (isCustomer ? "received" : "sent"),
        };
      });

      const convId = String(c.id);
      return {
        id: convId,
        personaId,
        personaName,
        scenarioId: c.scenario_id || c.scenarioId || undefined,
        currentTurn: c.current_turn ?? c.currentTurn ?? 0,
        maxTurns: c.max_turns ?? c.maxTurns ?? turns,
        status:
          c.needsHandoff || c.needs_handoff || c.status === "handoff" || c.status === "needs_handoff"
            ? "needs_handoff"
            : c.status === "waiting_approval"
            ? "paused"
            : c.status || "idle",
        needsHandoff: Boolean(
          c.needsHandoff || c.needs_handoff || c.status === "handoff" || c.status === "needs_handoff"
        ),
        handoffReason: c.handoff_reason || c.handoffReason || undefined,
        messages: msgs,
        isPinned: prevConv?.isPinned ?? false,
        isBlocked: prevConv?.isBlocked ?? false,
      };
    },
    [personas, turns]
  );

  // Fetch live personas from backend on mount
  useEffect(() => {
    let isMounted = true;
    apiClient
      .get<any>("/api/admin/sms/bootcamp/personas")
      .then((res) => {
        if (!isMounted) return;
        const rawList: any[] = Array.isArray(res) ? res : res?.personas ?? res?.data ?? [];
        const mapped: PersonaDefinition[] = rawList.map((p) => ({
          id: String(p.id),
          name: String(p.name),
          category: String(p.category || "GENERAL").toUpperCase(),
          badgeClass: getCategoryBadgeClass(p.category || ""),
          description: String(p.description || ""),
        }));
        setPersonas(mapped);
        setSelectedPersonaIds((prev) =>
          prev.length > 0 ? prev : mapped.slice(0, 5).map((p) => p.id)
        );
      })
      .catch((err: any) => {
        if (!isMounted) return;
        const msg = extractErrorMessage(err, "Failed to load Boot Camp personas.");
        setNotice({ type: "error", text: msg });
        toast.error(msg);
      });
    return () => {
      isMounted = false;
    };
  }, []);

  // Fetch available scenario packs from backend on mount
  useEffect(() => {
    let isMounted = true;
    apiClient
      .get<any>("/api/admin/sms/bootcamp/scenarios")
      .then((res) => {
        if (!isMounted) return;
        const packs = Array.isArray(res) ? res : res?.packs || [];
        setScenarioPacks(packs);
      })
      .catch((err: any) => {
        if (!isMounted) return;
        const msg = extractErrorMessage(err, "Failed to load Boot Camp scenarios.");
        setNotice({ type: "error", text: msg });
        toast.error(msg);
      });
    return () => {
      isMounted = false;
    };
  }, []);

  // Fetch providers list on mount
  useEffect(() => {
    let isMounted = true;
    apiClient
      .get<any>("/api/admin/providers")
      .then((res) => {
        if (!isMounted) return;
        const list = Array.isArray(res) ? res : res?.data ?? [];
        setProviders(list);
      })
      .catch(() => {});
    return () => {
      isMounted = false;
    };
  }, []);

  // Fetch persisted style profile on mount and provider change
  useEffect(() => {
    let isMounted = true;
    const fetchProfile = async () => {
      try {
        const url =
          selectedProviderId !== null
            ? `/api/admin/sms/bootcamp/profile?provider_id=${selectedProviderId}`
            : "/api/admin/sms/bootcamp/profile";
        const res = await apiClient.get<any>(url);
        if (isMounted && res) {
          const profile = res.active_profile || res.styleProfile || res.style_profile;
          if (profile) {
            setStyleProfile({ ...DEFAULT_STYLE_PROFILE, ...profile });
          }
          const prev = res.previous_profile || res.previousProfile;
          if (prev) {
            setPreviousProfile({ ...DEFAULT_STYLE_PROFILE, ...prev });
            setCanUndo(true);
          } else {
            setPreviousProfile(null);
            setCanUndo(false);
          }
        }
      } catch (err: any) {
        if (!isMounted) return;
        toast.error(extractErrorMessage(err, "Failed to load style profile"));
      }
    };
    fetchProfile();
    return () => {
      isMounted = false;
    };
  }, [selectedProviderId]);

  // Hydrate latest run for the active tenant/provider on mount or provider change
  useEffect(() => {
    let isMounted = true;
    const fetchLatestRun = async () => {
      try {
        const url =
          selectedProviderId !== null
            ? `/api/admin/sms/bootcamp/runs/latest?provider_id=${selectedProviderId}`
            : "/api/admin/sms/bootcamp/runs/latest";
        const latest = await apiClient.get<any>(url);
        if (!isMounted) return;
        const runData = latest?.run || null;
        if (!runData) {
          setActiveRunId(null);
          setConversations({});
          setActiveConversationId(null);
          setRunStatus("idle");
          return;
        }
        setActiveRunId(String(runData.id));
        const convList: any[] = Array.isArray(runData.conversations) ? runData.conversations : [];
        const nextConvs: Record<string, BootcampConversation> = {};
        convList.forEach((c) => {
          if (c && c.id) {
            nextConvs[String(c.id)] = mapBackendConversation(c);
          }
        });
        setConversations(nextConvs);
        setActiveConversationId((prev) =>
          prev && nextConvs[prev] ? prev : Object.keys(nextConvs)[0] || null
        );
        if (runData.status === "failed") {
          setRunStatus("failed");
          setNotice({
            type: "error",
            text: runData.error || "The latest Boot Camp run failed.",
          });
        } else if (runData.status === "waiting_approval" || runData.status === "paused") {
          setRunStatus("paused");
        } else if (
          runData.status === "running" ||
          runData.status === "completed" ||
          runData.status === "stopped"
        ) {
          setRunStatus(runData.status);
        } else {
          setRunStatus("idle");
        }
      } catch (err: any) {
        if (!isMounted) return;
        const msg = extractErrorMessage(err, "Failed to load latest Boot Camp run.");
        setNotice({ type: "error", text: msg });
      }
    };
    fetchLatestRun();
    return () => {
      isMounted = false;
    };
  }, [selectedProviderId, mapBackendConversation]);

  // Run action: START
  const handleStart = async () => {
    if (selectedPersonaIds.length === 0) {
      toast.warning("Select at least one persona to start Boot Camp.");
      return;
    }
    setNotice(null);
    try {
      const payload: any = {
        persona_ids: selectedPersonaIds,
        turns,
        max_turns: turns,
        style_profile: styleProfile,
        autonomy_level: autonomyLevel,
        scenario_ids: selectedScenarios.length ? selectedScenarios : undefined,
      };
      if (selectedProviderId !== null) {
        payload.provider_id = selectedProviderId;
      }
      const res = await apiClient.post<any>("/api/admin/sms/bootcamp/runs", payload);

      const runData = res?.run || res;
      if (!runData?.id) {
        const msg = "Backend did not return a valid Boot Camp run.";
        setNotice({ type: "error", text: msg });
        setRunStatus("failed");
        toast.error(msg);
        return;
      }

      setActiveRunId(String(runData.id));
      const nextConvs: Record<string, BootcampConversation> = {};
      (runData.conversations || []).forEach((c: any) => {
        if (c && c.id) {
          nextConvs[String(c.id)] = mapBackendConversation(c);
        }
      });
      setConversations(nextConvs);
      setActiveConversationId(
        runData.conversations?.[0]?.id ? String(runData.conversations[0].id) : null
      );

      if (runData.status === "failed") {
        const errMsg = runData.error || "Boot Camp simulation failed.";
        setRunStatus("failed");
        setNotice({ type: "error", text: errMsg });
        toast.error(errMsg);
        return;
      }

      setRunStatus(
        runData.status === "paused" || runData.status === "waiting_approval"
          ? "paused"
          : (runData.status as RunStatus) || "running"
      );
      toast.success("Tori Boot Camp started! Live backend simulation active.");
    } catch (err: any) {
      const msg = extractErrorMessage(err, "Failed to start Boot Camp run.");
      setNotice({ type: "error", text: msg });
      setRunStatus("failed");
      toast.error(msg);
    }
  };

  // Run action: PAUSE
  const handlePause = async () => {
    if (!activeRunId) {
      toast.error("No active Boot Camp run found to pause.");
      return;
    }
    try {
      const res = await apiClient.post<any>(
        `/api/admin/sms/bootcamp/runs/${activeRunId}/control`,
        { operation: "pause" }
      );
      const runData = res?.run || res;
      setRunStatus((runData?.status as RunStatus) || "paused");
      if (runData && Array.isArray(runData.conversations)) {
        const nextConvs: Record<string, BootcampConversation> = {};
        runData.conversations.forEach((c: any) => {
          if (c && c.id) {
            nextConvs[String(c.id)] = mapBackendConversation(c);
          }
        });
        setConversations(nextConvs);
      }
      toast.info("Boot Camp paused.");
    } catch (err: any) {
      const msg = extractErrorMessage(err, "Failed to pause Boot Camp.");
      setNotice({ type: "error", text: msg });
      toast.error(msg);
    }
  };

  // Run action: RESUME
  const handleResume = async () => {
    if (!activeRunId) {
      toast.error("No active Boot Camp run found to resume.");
      return;
    }
    try {
      const res = await apiClient.post<any>(
        `/api/admin/sms/bootcamp/runs/${activeRunId}/control`,
        { operation: "resume" }
      );
      const runData = res?.run || res;
      setRunStatus((runData?.status as RunStatus) || "running");
      if (runData && Array.isArray(runData.conversations)) {
        const nextConvs: Record<string, BootcampConversation> = {};
        runData.conversations.forEach((c: any) => {
          if (c && c.id) {
            nextConvs[String(c.id)] = mapBackendConversation(c);
          }
        });
        setConversations(nextConvs);
      }
      toast.success("Boot Camp resumed.");
    } catch (err: any) {
      const msg = extractErrorMessage(err, "Failed to resume Boot Camp.");
      setNotice({ type: "error", text: msg });
      toast.error(msg);
    }
  };

  // Run action: STOP
  const handleStop = async () => {
    if (!activeRunId) {
      toast.error("No active Boot Camp run found to stop.");
      return;
    }
    try {
      const res = await apiClient.post<any>(
        `/api/admin/sms/bootcamp/runs/${activeRunId}/control`,
        { operation: "stop" }
      );
      const runData = res?.run || res;
      setRunStatus((runData?.status as RunStatus) || "stopped");
      if (runData && Array.isArray(runData.conversations)) {
        const nextConvs: Record<string, BootcampConversation> = {};
        runData.conversations.forEach((c: any) => {
          if (c && c.id) {
            nextConvs[String(c.id)] = mapBackendConversation(c);
          }
        });
        setConversations(nextConvs);
      }
      toast.info("Boot Camp stopped.");
    } catch (err: any) {
      const msg = extractErrorMessage(err, "Failed to stop Boot Camp.");
      setNotice({ type: "error", text: msg });
      toast.error(msg);
    }
  };

  // Run action: RESET
  const handleReset = async () => {
    const selectedProvider = providers.find((p) => p.id === selectedProviderId);
    const label = selectedProvider ? `Reset Runs for ${selectedProvider.name}` : "Reset All Runs";
    try {
      const url =
        selectedProviderId !== null
          ? `/api/admin/sms/bootcamp/runs?provider_id=${selectedProviderId}`
          : "/api/admin/sms/bootcamp/runs";
      await apiClient.delete(url);
      setActiveRunId(null);
      setConversations({});
      setActiveConversationId(null);
      setRunStatus("idle");
      setNotice(null);
      toast.info(
        selectedProvider
          ? `Cleared Boot Camp test runs for ${selectedProvider.name}.`
          : "Cleared all Boot Camp test run threads."
      );
    } catch (err: any) {
      const msg = extractErrorMessage(err, `Failed to ${label.toLowerCase()}`);
      setNotice({ type: "error", text: msg });
      toast.error(msg);
    }
  };

  // Live Backend Polling (Every 2.5 seconds when active; zero client-side mock fallback)
  useEffect(() => {
    if (runStatus !== "running") {
      if (pollingRef.current) clearInterval(pollingRef.current);
      return;
    }

    pollingRef.current = setInterval(async () => {
      try {
        const url =
          selectedProviderId !== null
            ? `/api/admin/sms/bootcamp/runs/latest?provider_id=${selectedProviderId}`
            : "/api/admin/sms/bootcamp/runs/latest";
        const latest = await apiClient.get<any>(url);
        const runData = latest?.run || latest;
        if (!runData) {
          return;
        }
        if (runData.id) {
          setActiveRunId(String(runData.id));
        }

        const convList: any[] = Array.isArray(runData.conversations)
          ? runData.conversations
          : runData.conversations && typeof runData.conversations === "object"
          ? Object.values(runData.conversations)
          : [];

        if (convList.length > 0) {
          setConversations((prev) => {
            const next = { ...prev };
            convList.forEach((c) => {
              if (c && c.id) {
                const key = String(c.id);
                next[key] = mapBackendConversation(c, prev[key]);
              }
            });
            return next;
          });
        }

        if (runData.status === "failed") {
          const errMsg = runData.error || "Boot Camp simulation failed.";
          setRunStatus("failed");
          setNotice({ type: "error", text: errMsg });
          toast.error(errMsg);
        } else if (runData.status === "completed" || runData.status === "stopped") {
          setRunStatus(runData.status);
          if (runData.status === "completed") {
            toast.success("All persona test runs have completed!");
          }
        } else if (runData.status === "waiting_approval" || runData.status === "paused") {
          setRunStatus("paused");
        }
      } catch (err: any) {
        const msg = extractErrorMessage(err, "Failed to poll Boot Camp run status.");
        setNotice({ type: "error", text: msg });
      }
    }, 2500);

    return () => {
      if (pollingRef.current) clearInterval(pollingRef.current);
    };
  }, [runStatus, selectedProviderId, mapBackendConversation]);

  // Handle owner lesson response to information request (keeps polling active while thread resumes)
  const handleResolveLesson = async (answer: string) => {
    if (!activeConversation) return;
    const convId = activeConversation.id;

    try {
      const res = await apiClient.post<any>(
        `/api/admin/sms/bootcamp/conversations/${convId}/information-request/respond`,
        { information: answer }
      );
      if (res?.conversation) {
        const updated = mapBackendConversation(res.conversation, activeConversation);
        setConversations((prev) => ({
          ...prev,
          [updated.id]: updated,
        }));
        setNotice(null);
        if (updated.status === "running") {
          setRunStatus("running");
          toast.success("Lesson saved! Tori replied and the conversation is continuing.");
        } else {
          toast.success("Lesson saved! Tori retried the message with the new knowledge.");
        }
        return;
      }
      const msg = "The server did not return an updated Boot Camp conversation.";
      setNotice({ type: "error", text: msg });
      toast.error(msg);
    } catch (err: any) {
      const msg = extractErrorMessage(err, "Failed to respond to information request.");
      setNotice({ type: "error", text: msg });
      toast.error(msg);
    }
  };

  const handleDismissHandoff = async () => {
    if (!activeConversation) return;
    const convId = activeConversation.id;
    setConversations((prev) => {
      const next = { ...prev };
      const conv = next[convId];
      if (!conv) return prev;
      next[convId] = {
        ...conv,
        needsHandoff: false,
        status: conv.status === "needs_handoff" ? "paused" : conv.status,
      };
      return next;
    });
    toast.info("Information request dismissed.");
  };

  // Staff message injection
  const handleSendMessage = async (text: string) => {
    if (!activeConversation) return;
    const convId = activeConversation.id;

    try {
      const res = await apiClient.post<any>(
        `/api/admin/sms/bootcamp/conversations/${convId}/messages`,
        { body: text, author_type: "staff" }
      );
      if (res?.conversation) {
        const updated = mapBackendConversation(res.conversation, activeConversation);
        setConversations((prev) => ({
          ...prev,
          [updated.id]: updated,
        }));
        return;
      }
      toast.error("The server did not return an updated Boot Camp conversation.");
    } catch (err: any) {
      toast.error(extractErrorMessage(err, "Failed to send staff message."));
    }
  };

  // AI Correction Flag submission
  const handleSubmitCorrection = async (
    target: { messageId: string | number; text: string },
    reason: string,
    correctedWording?: string
  ) => {
    if (!activeConversation) return;
    const convId = activeConversation.id;

    const trimmedReason = reason?.trim() || "Manual response correction";
    const trimmedWording = correctedWording?.trim();

    try {
      await apiClient.post(`/api/admin/sms/bootcamp/conversations/${convId}/corrections`, {
        message_id: String(target.messageId),
        reason: trimmedReason,
        corrected_wording: trimmedWording || undefined,
      });
      toast.success("Correction saved to learning queue");
    } catch (err: any) {
      toast.error(extractErrorMessage(err, "Failed to save correction"));
      return;
    }

    if (trimmedWording) {
      setConversations((prev) => {
        const next = { ...prev };
        const conv = next[convId];
        if (!conv) return prev;
        next[convId] = {
          ...conv,
          messages: conv.messages.map((m) =>
            String(m.id) === String(target.messageId) ? { ...m, text: trimmedWording } : m
          ),
        };
        return next;
      });
    }
  };

  // Draft Actions (Level 1 per-turn review)
  const handleApproveDraft = async (msgId: string | number) => {
    if (!activeConversation) return;
    const convId = activeConversation.id;

    try {
      const res = await apiClient.post<any>(
        `/api/admin/sms/bootcamp/conversations/${convId}/drafts/${msgId}/review`,
        { action: "approve" }
      );
      if (res?.conversation) {
        const updated = mapBackendConversation(res.conversation, activeConversation);
        setConversations((prev) => ({
          ...prev,
          [updated.id]: updated,
        }));
        if (updated.status === "running") {
          setRunStatus("running");
        }
        toast.success("Draft approved and sent. Turn advanced.");
        return;
      }
      toast.error("The server did not return an updated Boot Camp conversation.");
    } catch (err: any) {
      const msg = extractErrorMessage(err, "Failed to approve draft");
      setNotice({ type: "error", text: msg });
      toast.error(msg);
    }
  };

  const handleDiscardDraft = async (msgId: string | number) => {
    if (!activeConversation) return;
    const convId = activeConversation.id;

    try {
      const res = await apiClient.post<any>(
        `/api/admin/sms/bootcamp/conversations/${convId}/drafts/${msgId}/review`,
        { action: "discard" }
      );
      if (res?.conversation) {
        const updated = mapBackendConversation(res.conversation, activeConversation);
        setConversations((prev) => ({
          ...prev,
          [updated.id]: updated,
        }));
        toast.info("Draft discarded.");
        return;
      }
      toast.error("The server did not return an updated Boot Camp conversation.");
    } catch (err: any) {
      toast.error(extractErrorMessage(err, "Failed to discard draft"));
    }
  };

  const handleEditAndSendDraft = async (msgId: string | number, text: string) => {
    if (!activeConversation) return;
    const convId = activeConversation.id;

    try {
      const res = await apiClient.post<any>(
        `/api/admin/sms/bootcamp/conversations/${convId}/drafts/${msgId}/review`,
        { action: "approve", text }
      );
      if (res?.conversation) {
        const updated = mapBackendConversation(res.conversation, activeConversation);
        setConversations((prev) => ({
          ...prev,
          [updated.id]: updated,
        }));
        if (updated.status === "running") {
          setRunStatus("running");
        }
        toast.success("Edited draft sent. Turn advanced.");
        return;
      }
      toast.error("The server did not return an updated Boot Camp conversation.");
    } catch (err: any) {
      const msg = extractErrorMessage(err, "Failed to send edited draft");
      setNotice({ type: "error", text: msg });
      toast.error(msg);
    }
  };

  const handleToggleAi = async () => {
    if (runStatus === "running") {
      handlePause();
    } else {
      handleResume();
    }
  };

  const handleTogglePin = async () => {
    if (!activeConversation) return;
    const convId = activeConversation.id;
    const newPinned = !activeConversation.isPinned;
    setConversations((prev) => {
      const next = { ...prev };
      if (!next[convId]) return prev;
      next[convId] = { ...next[convId], isPinned: newPinned };
      return next;
    });
    toast.success(newPinned ? "Thread pinned." : "Thread unpinned.");
  };

  const handleToggleBlock = async () => {
    if (!activeConversation) return;
    const convId = activeConversation.id;
    const newBlocked = !activeConversation.isBlocked;
    setConversations((prev) => {
      const next = { ...prev };
      if (!next[convId]) return prev;
      next[convId] = { ...next[convId], isBlocked: newBlocked };
      return next;
    });
    toast.success(newBlocked ? "Contact blocked in simulation." : "Contact unblocked.");
  };

  // Map active conversation messages to ThreadMessage[]
  const mappedMessages: ThreadMessage[] = useMemo(() => {
    if (!activeConversation) return [];
    return activeConversation.messages.map((m) => {
      const isCustomer = m.sender === "customer";
      const isAi = m.sender === "tori";
      return {
        id: m.id,
        kind: "message",
        direction: isCustomer ? "inbound" : "outbound",
        authorType: isCustomer ? "customer" : isAi ? "ai" : "staff",
        authorName: m.authorName,
        body: m.text,
        status: m.status || (isCustomer ? "received" : "sent"),
        occurredAt: m.timestamp,
      };
    });
  }, [activeConversation]);

  // Toggle Persona selection
  const togglePersona = (pid: string) => {
    if (selectedPersonaIds.includes(pid)) {
      if (selectedPersonaIds.length === 1) {
        toast.warning("Keep at least one persona selected.");
        return;
      }
      setSelectedPersonaIds(selectedPersonaIds.filter((id) => id !== pid));
    } else {
      setSelectedPersonaIds([...selectedPersonaIds, pid]);
    }
  };

  // Select all / clear personas
  const selectAllPersonas = () => {
    setSelectedPersonaIds(personas.map((p) => p.id));
  };

  const clearPersonas = () => {
    if (personas.length > 0) {
      setSelectedPersonaIds([personas[0].id]);
    }
  };

  // Style Laboratory Sliders Change
  const handleSliderChange = (dim: keyof BootcampStyleProfile, val: number) => {
    setStyleProfile((prev) => ({ ...prev, [dim]: val }));
  };

  // Apply to Tori
  const handleApplyProfile = async () => {
    try {
      const prior = { ...styleProfile };
      const payload: any = {
        styleProfile,
      };
      if (selectedProviderId !== null) {
        payload.provider_id = selectedProviderId;
      }
      const res = await apiClient.post<any>("/api/admin/sms/bootcamp/profile/apply", payload);
      setPreviousProfile(prior);
      setCanUndo(true);
      if (res?.active_profile) {
        setStyleProfile({ ...DEFAULT_STYLE_PROFILE, ...res.active_profile });
      }
      toast.success("Style profile applied to Tori!");
    } catch (err: any) {
      toast.error(extractErrorMessage(err, "Failed to apply style profile"));
    }
  };

  // Undo profile
  const handleUndoProfile = async () => {
    if (!canUndo) return;
    try {
      const payload: any = {};
      if (selectedProviderId !== null) {
        payload.provider_id = selectedProviderId;
      }
      const res = await apiClient.post<any>("/api/admin/sms/bootcamp/profile/undo", payload);
      if (res?.active_profile) {
        setStyleProfile({ ...DEFAULT_STYLE_PROFILE, ...res.active_profile });
      } else if (previousProfile) {
        setStyleProfile({ ...previousProfile });
      }
      setCanUndo(false);
      setPreviousProfile(null);
      toast.info("Reverted to previous style profile.");
    } catch (err: any) {
      toast.error(extractErrorMessage(err, "Failed to undo style profile"));
    }
  };

  // Status Pill component
  const renderStatusPill = () => {
    switch (runStatus) {
      case "running":
        return (
          <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-bold bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border border-emerald-500/20">
            <span className="h-2 w-2 rounded-full bg-emerald-500 animate-pulse" />
            <span>Running</span>
          </div>
        );
      case "paused":
        return (
          <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-bold bg-amber-500/10 text-amber-600 dark:text-amber-400 border border-amber-500/20">
            <span className="h-2 w-2 rounded-full bg-amber-500" />
            <span>Paused</span>
          </div>
        );
      case "failed":
        return (
          <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-bold bg-rose-500/10 text-rose-600 dark:text-rose-400 border border-rose-500/20">
            <span className="h-2 w-2 rounded-full bg-rose-500" />
            <span>Failed</span>
          </div>
        );
      case "completed":
        return (
          <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-bold bg-slate-500/10 text-slate-600 dark:text-slate-400 border border-slate-500/20">
            <span className="h-2 w-2 rounded-full bg-slate-400" />
            <span>Completed</span>
          </div>
        );
      case "stopped":
        return (
          <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-bold bg-slate-500/10 text-slate-600 dark:text-slate-400 border border-slate-500/20">
            <span className="h-2 w-2 rounded-full bg-slate-400" />
            <span>Stopped</span>
          </div>
        );
      default:
        return (
          <div className="flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-semibold bg-slate-100 dark:bg-slate-800 text-slate-500 border border-slate-200 dark:border-slate-700">
            <span className="h-2 w-2 rounded-full bg-slate-400" />
            <span>Idle</span>
          </div>
        );
    }
  };

  const hasLiveConversations = Object.keys(conversations).length > 0;

  return (
    <div className="flex flex-col h-full min-h-0 bg-background text-foreground">
      {/* 1. Header Toolbar */}
      <header className="flex flex-wrap items-center justify-between gap-3 p-3 sm:px-4 sm:py-3 border-b border-border bg-card shrink-0">
        <div className="flex items-center gap-3">
          <div className="p-2 rounded-xl bg-primary text-primary-foreground shadow-xs">
            <Bot className="h-5 w-5" />
          </div>
          <div>
            <div className="flex items-center gap-2 flex-wrap">
              <h1 className="text-base sm:text-lg font-bold tracking-tight">Tori Boot Camp</h1>
              {renderStatusPill()}
              {providers.length > 0 && (
                <div className="flex items-center gap-1.5 ml-1">
                  <span className="text-[11px] text-muted-foreground font-medium">Provider:</span>
                  <select
                    value={selectedProviderId ?? ""}
                    disabled={runStatus === "running"}
                    onChange={(e) =>
                      setSelectedProviderId(e.target.value ? Number(e.target.value) : null)
                    }
                    aria-label="Select provider"
                    className="h-6 text-xs rounded-md border border-border bg-card px-2 py-0 font-medium text-foreground focus:outline-none focus:ring-1 focus:ring-primary cursor-pointer disabled:opacity-50"
                  >
                    <option value="">Tenant Global</option>
                    {providers.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                </div>
              )}
            </div>
            <p className="text-[11px] sm:text-xs text-muted-foreground">
              Live AI runtime simulation · read-only tools · no SMS or bookings created
            </p>
          </div>
        </div>

        {/* Toolbar Action Buttons */}
        <div className="flex items-center gap-1.5 sm:gap-2 flex-wrap">
          {/* Start / Pause / Resume / Stop Controls */}
          {runStatus === "idle" ||
          runStatus === "stopped" ||
          runStatus === "completed" ||
          runStatus === "failed" ? (
            <Button
              type="button"
              size="sm"
              onClick={handleStart}
              disabled={selectedPersonaIds.length === 0}
              className="h-8 text-xs gap-1.5 bg-emerald-600 hover:bg-emerald-700 text-white font-semibold shadow-xs"
            >
              <Play className="h-3.5 w-3.5 fill-current" />
              <span>Start</span>
            </Button>
          ) : runStatus === "running" ? (
            <>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={handlePause}
                className="h-8 text-xs gap-1.5 border-amber-300 text-amber-700 hover:bg-amber-50 dark:border-amber-700 dark:text-amber-300"
              >
                <Pause className="h-3.5 w-3.5" />
                <span>Pause</span>
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={handleStop}
                className="h-8 text-xs gap-1.5 border-border text-foreground hover:bg-muted"
              >
                <Square className="h-3.5 w-3.5" />
                <span>Stop</span>
              </Button>
            </>
          ) : (
            /* Paused */
            <>
              <Button
                type="button"
                size="sm"
                onClick={handleResume}
                className="h-8 text-xs gap-1.5 bg-emerald-600 hover:bg-emerald-700 text-white font-semibold shadow-xs"
              >
                <Play className="h-3.5 w-3.5 fill-current" />
                <span>Resume</span>
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={handleStop}
                className="h-8 text-xs gap-1.5 border-border text-foreground hover:bg-muted"
              >
                <Square className="h-3.5 w-3.5" />
                <span>Stop</span>
              </Button>
            </>
          )}

          {/* Reset Button */}
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={handleReset}
            className="h-8 text-xs gap-1 text-muted-foreground hover:text-rose-600"
            title={
              selectedProviderId !== null && providers.find((p) => p.id === selectedProviderId)
                ? `Reset Runs for ${providers.find((p) => p.id === selectedProviderId)?.name}`
                : "Reset All Runs"
            }
          >
            <RotateCcw className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">
              {selectedProviderId !== null && providers.find((p) => p.id === selectedProviderId)
                ? `Reset (${providers.find((p) => p.id === selectedProviderId)?.name})`
                : "Reset All"}
            </span>
          </Button>

          {/* Bootcamp Settings Shortcut Button */}
          <Sheet open={settingsSheetOpen} onOpenChange={setSettingsSheetOpen}>
            <SheetTrigger asChild>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-8 text-xs gap-1.5 border-primary/20 text-primary bg-primary/5 hover:bg-primary/10"
              >
                <Settings className="h-3.5 w-3.5" />
                <span>Settings</span>
              </Button>
            </SheetTrigger>
            <SheetContent
              side="right"
              className="w-full sm:max-w-xl md:max-w-2xl overflow-y-auto p-4 sm:p-6"
            >
              <SheetHeader className="mb-4">
                <SheetTitle className="text-base font-bold flex items-center gap-2">
                  <Bot className="h-4 w-4 text-primary" />
                  Bootcamp Isolated Settings
                </SheetTitle>
              </SheetHeader>
              <BootcampSettingsTab
                onBackToBootcamp={() => setSettingsSheetOpen(false)}
                initialProviderId={selectedProviderId}
              />
            </SheetContent>
          </Sheet>

          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => navigate("/admin/assistant-studio/prompt-composer")}
            className="h-8 text-[11px] text-muted-foreground hover:text-primary hidden md:inline-flex"
          >
            Open in Studio
          </Button>
        </div>
      </header>

      {/* Real-Time Notice / Error Banner */}
      {notice && (
        <div
          role={notice.type === "error" ? "alert" : "status"}
          className={`px-4 py-2 text-xs flex items-center justify-between shrink-0 ${
            notice.type === "error"
              ? "bg-rose-50 dark:bg-rose-950/40 border-b border-rose-200 dark:border-rose-900 text-rose-800 dark:text-rose-200"
              : "bg-primary/10 dark:bg-primary/20 border-b border-primary/20 text-primary dark:text-primary-foreground"
          }`}
        >
          <span>{notice.text}</span>
          <button
            type="button"
            onClick={() => setNotice(null)}
            className="text-[10px] font-bold underline ml-2 cursor-pointer"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* 2. Responsive 3-Column Layout */}
      <div className="flex-1 min-h-0 flex flex-col lg:flex-row overflow-hidden">
        {/* LEFT COLUMN: Personas & Turn Controls */}
        <aside className="w-full lg:w-72 xl:w-80 shrink-0 border-b lg:border-b-0 lg:border-r border-border border-t-2 border-t-indigo-500/80 bg-card flex flex-col min-h-0 relative">
          {/* Compact Header Controls */}
          <div className="p-2.5 border-b border-border space-y-1.5 shrink-0 bg-gradient-to-b from-indigo-950/20 via-card/80 to-card backdrop-blur-sm">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1.5 text-xs font-bold text-foreground">
                <Users className="h-3.5 w-3.5 text-indigo-500 dark:text-indigo-400" />
                <span>
                  Personas {selectedPersonaIds.length}/{personas.length}
                </span>
              </div>
              <div className="flex items-center gap-1 text-[11px]">
                <button
                  type="button"
                  onClick={selectAllPersonas}
                  disabled={personas.length === 0 || runStatus === "running"}
                  className="text-primary hover:underline font-medium px-1 cursor-pointer disabled:opacity-50"
                >
                  Select all
                </button>
                <span className="text-border">|</span>
                <button
                  type="button"
                  onClick={clearPersonas}
                  disabled={personas.length === 0 || runStatus === "running"}
                  className="text-muted-foreground hover:text-foreground font-medium px-1 cursor-pointer disabled:opacity-50"
                >
                  Clear
                </button>
              </div>
            </div>

            {/* Mobile Responsive Selector (Visible on small screens) */}
            {hasLiveConversations && (
              <div className="block lg:hidden">
                <label
                  htmlFor="mobile-persona-select"
                  className="text-[10px] font-bold uppercase text-muted-foreground mb-0.5 block"
                >
                  Active Thread View
                </label>
                <select
                  id="mobile-persona-select"
                  value={activeConversation?.id || ""}
                  onChange={(e) => setActiveConversationId(e.target.value)}
                  className="w-full h-7 px-2 text-xs rounded-md border border-border bg-background text-foreground"
                >
                  {Object.values(conversations).map((conv) => {
                    const p = personas.find((item) => item.id === conv.personaId);
                    const handoffFlag = conv?.needsHandoff ? " (Needs Handoff)" : "";
                    const scenarioFlag = conv?.scenarioId ? ` [${conv.scenarioId}]` : "";
                    return (
                      <option key={conv.id} value={conv.id}>
                        {conv.personaName} [{p?.category || "SIM"}]{scenarioFlag}
                        {handoffFlag}
                      </option>
                    );
                  })}
                </select>
              </div>
            )}

            {/* Turns / Iterations per Thread - Compact Inline Row */}
            <div className="flex items-center justify-between gap-2 pt-0.5">
              <span className="text-[11px] font-semibold text-muted-foreground shrink-0 whitespace-nowrap">
                Turns/Thread: <span className="font-mono font-bold text-primary">{turns}</span>
              </span>
              <input
                type="range"
                min="2"
                max="12"
                step="1"
                value={turns}
                disabled={runStatus === "running"}
                onChange={(e) => setTurns(Number(e.target.value))}
                aria-label="Turns per thread"
                className="flex-1 h-1.5 bg-muted rounded-lg appearance-none cursor-pointer accent-primary disabled:opacity-50"
                title={`Turns per thread: ${turns} (range 2 - 12)`}
              />
            </div>

            {/* Autonomy Level Selector - Compact Group */}
            <div className="space-y-1 pt-1 border-t border-border">
              <div className="flex items-center justify-between text-xs">
                <span className="text-[11px] font-semibold text-muted-foreground">
                  Autonomy Level
                </span>
                <span className="text-[10px] text-muted-foreground truncate max-w-[155px]">
                  {autonomyLevel === 1
                    ? "Review Every Turn"
                    : autonomyLevel === 2
                    ? "Semi-Autonomous"
                    : "Full Sim"}
                </span>
              </div>
              <div className="grid grid-cols-3 gap-1 p-0.5 rounded-md bg-muted/60 border border-border">
                <button
                  type="button"
                  onClick={() => setAutonomyLevel(1)}
                  disabled={runStatus === "running"}
                  className={`h-6 text-[11px] px-1 rounded font-medium transition-all text-center flex items-center justify-center cursor-pointer disabled:opacity-50 ${
                    autonomyLevel === 1
                      ? "bg-card text-primary font-bold shadow-xs border border-border"
                      : "text-muted-foreground hover:text-foreground"
                  }`}
                  title="Level 1: Review Every Turn — Pauses on drafts for human sign-off"
                >
                  L1 Review
                </button>
                <button
                  type="button"
                  onClick={() => setAutonomyLevel(2)}
                  disabled={runStatus === "running"}
                  className={`h-6 text-[11px] px-1 rounded font-medium transition-all text-center flex items-center justify-center cursor-pointer disabled:opacity-50 ${
                    autonomyLevel === 2
                      ? "bg-card text-primary font-bold shadow-xs border border-border"
                      : "text-muted-foreground hover:text-foreground"
                  }`}
                  title="Level 2: Semi-Autonomous (Default) — Pauses on handoffs & knowledge gaps"
                >
                  L2 Semi
                </button>
                <button
                  type="button"
                  onClick={() => setAutonomyLevel(3)}
                  disabled={runStatus === "running"}
                  className={`h-6 text-[11px] px-1 rounded font-medium transition-all text-center flex items-center justify-center cursor-pointer disabled:opacity-50 ${
                    autonomyLevel === 3
                      ? "bg-card text-primary font-bold shadow-xs border border-border"
                      : "text-muted-foreground hover:text-foreground"
                  }`}
                  title="Level 3: Full Simulation — Executes all turns completely autonomously"
                >
                  L3 Full
                </button>
              </div>
            </div>

            {/* Test Scenario Selector - Compact */}
            <div className="space-y-1 pt-1 border-t border-border">
              <div className="flex items-center justify-between text-xs">
                <label
                  htmlFor="bootcamp-scenario-select"
                  className="text-[11px] font-semibold text-muted-foreground"
                >
                  Test Scenario
                </label>
                {selectedScenarios.length > 0 && (
                  <button
                    type="button"
                    onClick={() => setSelectedScenarios([])}
                    className="text-[10px] text-primary hover:underline font-medium cursor-pointer"
                  >
                    Reset
                  </button>
                )}
              </div>
              <select
                id="bootcamp-scenario-select"
                value={selectedScenarios[0] || ""}
                disabled={runStatus === "running"}
                onChange={(e) => {
                  const val = e.target.value;
                  setSelectedScenarios(val ? [val] : []);
                }}
                className="w-full h-7 px-2 text-[11px] rounded-md border border-border bg-card text-foreground cursor-pointer focus:outline-none focus:ring-1 focus:ring-primary disabled:opacity-50"
              >
                <option value="">All Scenarios (Balanced)</option>
                {scenarioPacks.map((pack) => (
                  <optgroup key={pack.id} label={pack.title}>
                    {(pack.scenarios || []).map((sc) => (
                      <option key={sc.id} value={sc.id}>
                        {sc.title}
                      </option>
                    ))}
                  </optgroup>
                ))}
              </select>
              {selectedScenarios.length > 0 &&
                (() => {
                  const activeSc = scenarioPacks
                    .flatMap((p) => p.scenarios || [])
                    .find((s) => s.id === selectedScenarios[0]);
                  return activeSc ? (
                    <div className="px-2 py-1 rounded bg-primary/5 border border-primary/20 text-[10px] text-primary">
                      <span className="font-semibold mr-1">{activeSc.title}:</span>
                      <span className="text-muted-foreground line-clamp-1">
                        {activeSc.description}
                      </span>
                    </div>
                  ) : null;
                })()}
            </div>
          </div>

          {/* Threads / Personas list */}
          <div className="hidden lg:flex flex-1 flex-col overflow-y-auto p-2 space-y-1.5 no-scrollbar">
            {!hasLiveConversations || runStatus === "idle" || runStatus === "failed"
              ? personas.map((persona) => {
                  const isSelected = selectedPersonaIds.includes(persona.id);
                  const conv = Object.values(conversations).find(
                    (c) => c.personaId === persona.id
                  );
                  const isActive = Boolean(conv && activeConversation?.id === conv.id);
                  const needsHandoff = conv?.needsHandoff === true;

                  return (
                    <div
                      key={persona.id}
                      onClick={() => {
                        if (conv) {
                          setActiveConversationId(conv.id);
                        } else {
                          togglePersona(persona.id);
                        }
                      }}
                      className={`p-2.5 rounded-lg border transition-all cursor-pointer text-xs relative ${
                        isActive
                          ? "border-primary bg-primary/5 shadow-xs"
                          : isSelected
                          ? "border-primary/40 bg-card hover:border-primary/60"
                          : "border-border bg-card hover:border-slate-300 dark:hover:border-slate-700"
                      }`}
                    >
                      <div className="flex items-start justify-between gap-1.5 mb-1">
                        <div className="flex items-center gap-2 min-w-0">
                          <input
                            type="checkbox"
                            checked={isSelected}
                            onClick={(e) => e.stopPropagation()}
                            onChange={() => togglePersona(persona.id)}
                            aria-label={`Select ${persona.name}`}
                            className="rounded border-slate-300 text-primary focus:ring-primary accent-primary h-3.5 w-3.5 cursor-pointer"
                          />
                          <span className="font-bold truncate text-foreground">{persona.name}</span>
                        </div>

                        <div className="flex items-center gap-1 shrink-0">
                          {needsHandoff && (
                            <span title="Action required: Missing information handoff">
                              <AlertTriangle className="h-3.5 w-3.5 text-amber-500 animate-pulse" />
                            </span>
                          )}
                          <span
                            className={`text-[9px] font-bold px-1.5 py-0.2 rounded border ${persona.badgeClass}`}
                          >
                            {persona.category}
                          </span>
                        </div>
                      </div>

                      <p className="text-[11px] text-muted-foreground line-clamp-1 ml-5.5">
                        {persona.description}
                      </p>

                      {conv && (
                        <div className="mt-1 ml-5.5 flex items-center justify-between text-[10px] text-muted-foreground">
                          <span>
                            Turn {conv.currentTurn}/{conv.maxTurns}
                          </span>
                          <span className="capitalize">{conv.status.replace("_", " ")}</span>
                        </div>
                      )}
                    </div>
                  );
                })
              : Object.values(conversations).map((conv) => {
                  const persona = personas.find((p) => p.id === conv.personaId);
                  const isActive = activeConversation?.id === conv.id;
                  const needsHandoff = conv.needsHandoff === true;

                  return (
                    <div
                      key={conv.id}
                      onClick={() => setActiveConversationId(conv.id)}
                      className={`p-2.5 rounded-lg border transition-all cursor-pointer text-xs relative ${
                        isActive
                          ? "border-primary bg-primary/5 shadow-xs"
                          : "border-border bg-card hover:border-slate-300 dark:hover:border-slate-700"
                      }`}
                    >
                      <div className="flex items-start justify-between gap-1.5 mb-1">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className="font-bold truncate text-foreground">
                            {conv.personaName}
                          </span>
                          {conv.scenarioId && (
                            <span className="text-[9px] px-1.5 py-0.2 rounded bg-muted text-muted-foreground font-mono">
                              {conv.scenarioId}
                            </span>
                          )}
                        </div>

                        <div className="flex items-center gap-1 shrink-0">
                          {needsHandoff && (
                            <span title="Action required: Missing information handoff">
                              <AlertTriangle className="h-3.5 w-3.5 text-amber-500 animate-pulse" />
                            </span>
                          )}
                          {persona && (
                            <span
                              className={`text-[9px] font-bold px-1.5 py-0.2 rounded border ${persona.badgeClass}`}
                            >
                              {persona.category}
                            </span>
                          )}
                        </div>
                      </div>

                      <div className="mt-1 flex items-center justify-between text-[10px] text-muted-foreground">
                        <span>
                          Turn {conv.currentTurn}/{conv.maxTurns}
                        </span>
                        <span className="capitalize">{conv.status.replace("_", " ")}</span>
                      </div>
                    </div>
                  );
                })}
          </div>
        </aside>

        {/* MIDDLE COLUMN: Interactive Conversation Stream */}
        <main className="flex-1 min-w-0 flex flex-col h-full bg-background/90 min-h-0 overflow-hidden relative shadow-inner">
          {activeConversation ? (
            <AssistantThreadPanel
              mode="bootcamp"
              conversationId={activeConversation.id}
              title={activeConversation.personaName}
              subtitle={`Bootcamp · Turn ${activeConversation.currentTurn} of ${activeConversation.maxTurns}`}
              statusBadge={
                activeConversation.needsHandoff
                  ? "Information Required"
                  : activeConversation.status.replace("_", " ")
              }
              isPinned={activeConversation.isPinned}
              isBlocked={activeConversation.isBlocked}
              aiActive={runStatus === "running"}
              isGenerating={activeConversation.status === "running" && runStatus === "running"}
              messages={mappedMessages}
              infoRequest={{
                hasRequest: activeConversation.needsHandoff,
                prompt:
                  activeConversation.handoffReason ||
                  "Tori needs operational clarification to continue this dialogue.",
              }}
              onSubmitInfoAnswer={handleResolveLesson}
              onDismissInfoRequest={handleDismissHandoff}
              onSendMessage={handleSendMessage}
              onToggleAi={handleToggleAi}
              onTogglePin={handleTogglePin}
              onToggleBlock={handleToggleBlock}
              onApproveDraft={handleApproveDraft}
              onDiscardDraft={handleDiscardDraft}
              onEditAndSendDraft={handleEditAndSendDraft}
              onSubmitCorrection={handleSubmitCorrection}
              customerName={activeConversation.personaName}
            />
          ) : (
            <div className="m-auto text-center text-xs text-muted-foreground py-12 px-4 space-y-1.5">
              <p className="font-semibold text-foreground">No active Boot Camp conversation</p>
              <p>
                Select one or more personas on the left and click <strong>Start</strong> to run a
                live AI simulation against your real business knowledge and read-only tools.
              </p>
            </div>
          )}
        </main>

        {/* RIGHT COLUMN: Style Laboratory */}
        <aside className="w-full lg:w-72 xl:w-80 shrink-0 border-t lg:border-t-0 lg:border-l border-border border-t-2 border-t-cyan-500/80 bg-card flex flex-col min-h-0 relative">
          <div className="p-3 border-b border-border shrink-0 bg-gradient-to-b from-cyan-950/20 via-card/80 to-card backdrop-blur-sm space-y-2">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-bold flex items-center gap-1.5 text-foreground">
                <Sliders className="h-4 w-4 text-cyan-600 dark:text-cyan-400" />
                Tori style laboratory
              </h2>
              <a
                href="/admin/assistant-studio?tab=prompts"
                className="text-[10px] text-primary hover:underline font-semibold flex items-center gap-1"
                title="Open Assistant Studio Prompt Composer"
              >
                <span>Studio</span>
                <span aria-hidden="true">&rarr;</span>
              </a>
            </div>
            <p className="text-[11px] text-muted-foreground leading-snug">
              Calibrate sandbox simulation traits for Boot Camp. Canonical baseline prompt policies
              and Style Lab priors are governed in{" "}
              <a
                href="/admin/assistant-studio?tab=prompts"
                className="text-primary hover:underline font-medium"
              >
                Assistant Studio
              </a>
              .
            </p>
          </div>

          {/* 8 Calibrated Traits (0 - 5) aligned with Assistant Studio & TRAIT_KEYS */}
          <div className="flex-1 overflow-y-auto p-3 space-y-3 no-scrollbar text-xs">
            {(
              [
                { key: "warmth", label: "Warmth", desc: "Empathy & emotional reassurance" },
                { key: "directness", label: "Directness", desc: "Concise brevity & fast booking" },
                { key: "wit", label: "Wit", desc: "Clever phrasing & quick repartee" },
                {
                  key: "sarcasm",
                  label: "Sarcasm",
                  desc: "Dry humor & banter (suppressed during distress)",
                },
                { key: "patience", label: "Patience", desc: "Gentle understanding for hesitations" },
                {
                  key: "flirtiness",
                  label: "Flirtiness",
                  desc: "Playfulness & charismatic warmth",
                },
                {
                  key: "cheerfulness",
                  label: "Cheerfulness",
                  desc: "Sunny optimism & enthusiastic tone",
                },
                {
                  key: "chattiness",
                  label: "Chattiness",
                  desc: "Descriptive background context",
                },
              ] as const
            ).map(({ key, label, desc }) => {
              const val = styleProfile[key];
              return (
                <div
                  key={key}
                  className="space-y-1.5 p-2 rounded-lg bg-muted/30 border border-border/60 hover:border-cyan-500/40 transition-colors"
                >
                  <div className="flex items-center justify-between">
                    <div>
                      <span className="font-semibold text-foreground text-xs">{label}</span>
                      <span className="text-[10px] text-muted-foreground block">{desc}</span>
                    </div>
                    <span className="font-mono font-bold text-xs px-2 py-0.5 rounded bg-cyan-500/10 text-cyan-600 dark:text-cyan-400 border border-cyan-500/30 tabular-nums shadow-xs">
                      {val}/5
                    </span>
                  </div>
                  <div className="relative py-1">
                    <input
                      type="range"
                      min="0"
                      max="5"
                      step="1"
                      value={val}
                      onChange={(e) => handleSliderChange(key, Number(e.target.value))}
                      aria-label={label}
                      className="w-full h-2 bg-slate-200 dark:bg-slate-700/80 rounded-lg appearance-none cursor-pointer accent-cyan-500 dark:accent-cyan-400 focus:outline-none focus:ring-1 focus:ring-cyan-500 transition-all"
                    />
                  </div>
                  <div className="flex justify-between font-mono text-[9px] text-muted-foreground/80 px-0.5">
                    <span>0 (None)</span>
                    <span>5 (Max)</span>
                  </div>
                </div>
              );
            })}
          </div>

          {/* Action Buttons: Apply & Undo */}
          <div className="p-3 border-t border-border bg-card/50 shrink-0 flex items-center justify-between gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={!canUndo}
              onClick={handleUndoProfile}
              className="h-8 text-xs gap-1"
            >
              <Undo2 className="h-3.5 w-3.5" />
              Undo
            </Button>

            <Button
              type="button"
              size="sm"
              onClick={handleApplyProfile}
              className="h-8 text-xs gap-1.5 bg-primary hover:bg-primary/90 text-primary-foreground font-semibold shadow-xs"
            >
              <Save className="h-3.5 w-3.5" />
              Apply to Tori
            </Button>
          </div>
        </aside>
      </div>
    </div>
  );
}
