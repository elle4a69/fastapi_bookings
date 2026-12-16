import { useState, useEffect, useRef, useCallback, useMemo } from "react";
import {
  Search,
  RefreshCw,
  Pin,
  X,
  MessageSquare,
  BrainCircuit,
  NotebookPen,
  CalendarDays,
  UserRound,
  ChevronRight,
  Flag,
  Clock3,
  Plus,
} from "lucide-react";
import { toast } from "sonner";
import { apiClient, authenticatedAdminFetch } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Textarea } from "@/components/ui/textarea";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet";
import { AssistantThreadPanel, type ThreadMessage } from "./assistant-thread-panel";
import { conversationStatePresentation } from "./operations-state";

interface SmsConversation {
  id: number;
  tenant_id: number;
  provider_id: number;
  sms_account_id: number;
  customer_address: string;
  client_id?: number;
  client_name?: string;
  state: string;
  unread_count: number;
  is_pinned: boolean;
  is_blocked: boolean;
  is_opted_out?: boolean;
  ai_enabled: boolean;
  last_activity_at: string;
  created_at: string;
  updated_at: string;
  priority?: "low" | "normal" | "high" | "urgent";
  sla_due_at?: string | null;
  booking_id?: number | null;
  arrival_id?: number | null;
  last_message_preview?: string | null;
  needs_review?: boolean;
}

interface TimelineAttachment {
  content_type?: string;
  filename?: string;
  size_bytes?: number;
  media_url: string;
}

interface TimelineItem {
  kind: "message" | "internal_note" | "event";
  id: number;
  body?: string;
  direction?: string;
  author_type?: string;
  status?: string;
  error_message?: string | null;
  outbound_job_id?: number | null;
  occurred_at: string;
  event_type?: string;
  author_id?: number;
  meta?: Record<string, unknown>;
  attachments?: TimelineAttachment[] | null;
}

interface KnowledgeProposal {
  id: number;
  proposal_type: string;
  status: string;
  user_query?: string | null;
  proposed_response?: string | null;
  provider_id?: number | null;
}

interface AssistantMessagesPageProps {
  onNavigate?: (tabId: string) => void;
}

export default function AssistantMessagesPage({ onNavigate }: AssistantMessagesPageProps = {}) {
  const [conversations, setConversations] = useState<SmsConversation[]>([]);
  const [selectedConversationId, setSelectedConversationId] = useState<number | null>(null);
  const [messages, setMessages] = useState<TimelineItem[]>([]);
  const [activeConv, setActiveConv] = useState<SmsConversation | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedSearch(searchQuery.trim());
    }, 250);
    return () => window.clearTimeout(timer);
  }, [searchQuery]);

  // Client Context & Internal Notes drawer state
  const [notesDrawerOpen, setNotesDrawerOpen] = useState(false);
  const [noteText, setNoteText] = useState("");
  const [submittingNote, setSubmittingNote] = useState(false);

  // Global Header Toggles (hydrated from GET /api/admin/operational-settings)
  const [globalAiActive, setGlobalAiActive] = useState(true);
  const [globalTrainActive, setGlobalTrainActive] = useState(false);
  const [showMessageAvatars, setShowMessageAvatars] = useState(true);
  const [aiTogglesSaving, setAiTogglesSaving] = useState(false);

  // Action in-flight state
  const [actionInFlight, setActionInFlight] = useState(false);

  // Information Request State
  const [hasInfoRequest, setHasInfoRequest] = useState(false);
  const [infoRequestPrompt, setInfoRequestPrompt] = useState("");

  // Track pending proposals for info request detection
  const [pendingProposals, setPendingProposals] = useState<KnowledgeProposal[]>([]);

  const selectedConvIdRef = useRef<number | null>(null);
  selectedConvIdRef.current = selectedConversationId;

  // Load conversations (server-side search includes historical message bodies)
  const loadConversations = useCallback(async (showToast = false, searchOverride?: string) => {
    try {
      const effectiveSearch = (searchOverride ?? debouncedSearch).trim();
      const query = effectiveSearch ? `?search=${encodeURIComponent(effectiveSearch)}` : "";
      const res = await apiClient.get<SmsConversation[]>(`/api/admin/sms/conversations${query}`);
      setConversations(res);

      if (selectedConvIdRef.current) {
        const found = res.find((c) => c.id === selectedConvIdRef.current);
        if (found) setActiveConv(found);
      }
      if (showToast) {
        toast.success("Inbox catch-up complete.");
      }
    } catch (err: any) {
      if (showToast) {
        toast.error(err.message || "Failed to refresh conversations.");
      }
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, [debouncedSearch]);

  // Load pending knowledge proposals for info requests
  const loadProposals = useCallback(async () => {
    try {
      const res = await apiClient.get<KnowledgeProposal[]>("/api/admin/sms/knowledge/proposals?status=pending");
      const list = Array.isArray(res) ? res : ((res as any)?.items || []);
      setPendingProposals(list);
    } catch {
      setPendingProposals([]);
    }
  }, []);

  // Hydrate Global AI, Training Mode & avatar display toggles from authoritative tenant operational settings
  const loadAiToggles = useCallback(async () => {
    try {
      const cfg = await apiClient.get<{
        global_ai_enabled?: boolean;
        training_mode_enabled?: boolean;
        show_message_avatars?: boolean;
      }>("/api/admin/operational-settings");
      if (typeof cfg.global_ai_enabled === "boolean") {
        setGlobalAiActive(cfg.global_ai_enabled);
      }
      if (typeof cfg.training_mode_enabled === "boolean") {
        setGlobalTrainActive(cfg.training_mode_enabled);
      }
      if (typeof cfg.show_message_avatars === "boolean") {
        setShowMessageAvatars(cfg.show_message_avatars);
      }
    } catch (err: any) {
      toast.error(err?.message || "Failed to load AI toggle settings.");
    }
  }, []);

  const handleToggleGlobalAi = async () => {
    if (aiTogglesSaving) return;
    const next = !globalAiActive;
    setAiTogglesSaving(true);
    try {
      const updated = await apiClient.patch<{
        global_ai_enabled: boolean;
        training_mode_enabled: boolean;
      }>("/api/admin/operational-settings/ai-toggles", {
        global_ai_enabled: next,
      });
      setGlobalAiActive(Boolean(updated.global_ai_enabled));
      setGlobalTrainActive(Boolean(updated.training_mode_enabled));
      toast.success(
        updated.global_ai_enabled
          ? "Global AI responses active."
          : "Global AI responses paused."
      );
    } catch (err: any) {
      toast.error(err?.message || "Failed to update Global AI setting.");
    } finally {
      setAiTogglesSaving(false);
    }
  };

  const handleToggleTrainingMode = async () => {
    if (aiTogglesSaving) return;
    const next = !globalTrainActive;
    setAiTogglesSaving(true);
    try {
      const updated = await apiClient.patch<{
        global_ai_enabled: boolean;
        training_mode_enabled: boolean;
      }>("/api/admin/operational-settings/ai-toggles", {
        training_mode_enabled: next,
      });
      setGlobalAiActive(Boolean(updated.global_ai_enabled));
      setGlobalTrainActive(Boolean(updated.training_mode_enabled));
      toast.success(
        updated.training_mode_enabled
          ? "Training mode enabled (AI replies held as drafts)."
          : "Training mode disabled."
      );
    } catch (err: any) {
      toast.error(err?.message || "Failed to update Training Mode setting.");
    } finally {
      setAiTogglesSaving(false);
    }
  };

  useEffect(() => {
    loadConversations();
    loadProposals();
    loadAiToggles();
    const interval = setInterval(() => {
      loadConversations();
      loadProposals();
    }, 10000);
    return () => clearInterval(interval);
  }, [loadConversations, loadProposals, loadAiToggles]);

  // Load messages for selected conversation
  const loadMessages = useCallback(async (convId: number) => {
    try {
      const [timeline, detail] = await Promise.all([
        apiClient.get<TimelineItem[]>(`/api/admin/sms/conversations/${convId}/timeline`),
        apiClient.get<SmsConversation>(`/api/admin/sms/conversations/${convId}`),
      ]);

      if (selectedConvIdRef.current === convId) {
        setMessages(timeline);
        setActiveConv(detail);
        // Clear local unread count
        setConversations((prev) =>
          prev.map((c) => (c.id === convId ? { ...c, unread_count: 0 } : c))
        );

        // Determine if thread has a pending info request
        const matchingProposal = pendingProposals.find(
          (p) => p.provider_id === detail.provider_id && p.proposal_type === "gap"
        );
        const needsReview = detail.state === "needs-review" || Boolean(detail.needs_review);

        if (matchingProposal || needsReview) {
          setHasInfoRequest(true);
          setInfoRequestPrompt(
            matchingProposal?.user_query ||
              detail.last_message_preview ||
              "Customer asked a question that Assistant cannot verify from knowledge."
          );
        } else {
          setHasInfoRequest(false);
          setInfoRequestPrompt("");
        }
      }
    } catch (err: any) {
      if (selectedConvIdRef.current === convId) {
        toast.error(err.message || "Failed to load thread messages.");
      }
    }
  }, [pendingProposals]);

  const selectConversation = useCallback((convId: number | null) => {
    setSelectedConversationId(convId);
    selectedConvIdRef.current = convId;
    setMessages([]);
    setActiveConv(null);
    setNotesDrawerOpen(false);
    setNoteText("");
    if (convId) {
      loadMessages(convId);
    }
  }, [loadMessages]);

  // Deep-link support: open ?conversation=<id> if present in URL
  const deepLinkAppliedRef = useRef(false);
  useEffect(() => {
    if (deepLinkAppliedRef.current) return;
    const params = new URLSearchParams(window.location.search);
    const convParam = params.get("conversation");
    if (convParam) {
      const parsed = Number(convParam);
      if (Number.isInteger(parsed) && parsed > 0) {
        deepLinkAppliedRef.current = true;
        selectConversation(parsed);
      }
    }
  }, [selectConversation]);

  // Submit internal staff note
  const handleSubmitNote = async () => {
    if (!selectedConversationId || !noteText.trim() || submittingNote) return;
    const convId = selectedConversationId;
    setSubmittingNote(true);
    try {
      await apiClient.post(`/api/admin/sms/conversations/${convId}/notes`, {
        text: noteText.trim(),
      });
      setNoteText("");
      toast.success("Internal note added.");
      await loadMessages(convId);
      loadConversations();
    } catch (err: any) {
      toast.error(err?.message || "Failed to add internal note.");
    } finally {
      setSubmittingNote(false);
    }
  };

  // Refresh active thread and inbox when SSE reports an SMS delivery failure or stall
  useEffect(() => {
    const onDeliveryEvent = () => {
      void loadConversations();
      if (selectedConvIdRef.current) {
        void loadMessages(selectedConvIdRef.current);
      }
    };
    window.addEventListener("fb:sms-delivery-event", onDeliveryEvent);
    return () => window.removeEventListener("fb:sms-delivery-event", onDeliveryEvent);
  }, [loadConversations, loadMessages]);

  // Retry failed or stalled outbound SMS/MMS message
  const handleRetryMessage = async (msgId: string | number) => {
    if (!selectedConversationId || actionInFlight) return;
    setActionInFlight(true);
    try {
      await apiClient.post(
        `/api/admin/sms/conversations/${selectedConversationId}/messages/${msgId}/retry`,
        {}
      );
      toast.success("Message queued for retry.");
      await loadMessages(selectedConversationId);
      await loadConversations();
    } catch (err: any) {
      toast.error(err?.message || "Failed to retry message.");
    } finally {
      setActionInFlight(false);
    }
  };

  // Send manual reply
  const handleSend = async (textToSend: string) => {
    if (!selectedConversationId || !activeConv || actionInFlight) return;
    if (activeConv.is_blocked) {
      toast.error("Cannot send SMS: Contact is currently blocked.");
      return;
    }

    const convId = selectedConversationId;
    const optimistic: TimelineItem = {
      kind: "message",
      id: -Date.now(),
      body: textToSend,
      direction: "outbound",
      author_type: "staff",
      status: "queued",
      occurred_at: new Date().toISOString(),
    };
    setMessages((prev) => [...prev, optimistic]);

    try {
      await apiClient.post(`/api/admin/sms/conversations/${convId}/messages`, {
        body: textToSend,
        client_request_id: crypto.randomUUID(),
      });
      loadMessages(convId);
      loadConversations();
    } catch (err: any) {
      toast.error(err.message || "Failed to send message.");
      setMessages((prev) => prev.filter((m) => m.id !== optimistic.id));
      throw err;
    }
  };

  // Send manual MMS photo via authenticatedAdminFetch (FormData)
  const handleSendMms = async (file: File, caption: string) => {
    if (!selectedConversationId || !activeConv || actionInFlight) return;
    if (activeConv.is_blocked) {
      toast.error("Cannot send MMS: Contact is currently blocked.");
      return;
    }

    const convId = selectedConversationId;
    const formData = new FormData();
    formData.append("file", file);
    if (caption.trim()) {
      formData.append("caption", caption.trim());
    }
    formData.append("client_request_id", crypto.randomUUID());

    const response = await authenticatedAdminFetch(
      `/api/admin/sms/conversations/${convId}/messages/mms`,
      {
        method: "POST",
        body: formData,
      }
    );

    if (!response.ok) {
      let detail = `Failed to send MMS (${response.status})`;
      try {
        const errBody = await response.json();
        if (errBody?.detail) detail = String(errBody.detail);
      } catch {
        // Keep status message
      }
      toast.error(detail);
      throw new Error(detail);
    }

    toast.success("MMS photo queued for delivery.");
    await loadMessages(convId);
    await loadConversations();
  };

  // Real Catch-up: trigger backend AI catch-up for oldest unanswered conversation
  const handleCatchUp = async () => {
    if (refreshing) return;
    setRefreshing(true);
    try {
      const res = await apiClient.post<{
        processed: boolean;
        conversation_id?: number;
        outcome: string;
        remaining: number;
      }>("/api/admin/sms/conversations/catch-up", {});

      if (!res.processed) {
        toast.success("All recent conversations are caught up.");
      } else if (res.outcome === "sent") {
        toast.success(
          res.remaining > 0
            ? `Catch-up sent (${res.remaining} remaining).`
            : "Catch-up reply sent."
        );
      } else {
        toast.info("Catch-up flagged conversation for staff review.");
      }
      await loadConversations(false);
    } catch (err: any) {
      toast.error(err.message || "Catch-up failed.");
    } finally {
      setRefreshing(false);
    }
  };

  // Delete a single message from the active conversation
  const handleDeleteMessage = async (msgId: string | number) => {
    if (!selectedConversationId || actionInFlight) return;
    const convId = selectedConversationId;
    setActionInFlight(true);
    try {
      await apiClient.delete(`/api/admin/sms/conversations/${convId}/messages/${msgId}`);
      toast.success("Message deleted.");
      await loadMessages(convId);
      await loadConversations();
    } catch (err: any) {
      toast.error(err?.message || "Failed to delete message.");
      throw err;
    } finally {
      setActionInFlight(false);
    }
  };

  // Inline rename contact on the active conversation
  const handleRenameContact = async (name: string) => {
    if (!selectedConversationId || actionInFlight) return;
    const cleaned = name.trim();
    if (!cleaned) return;
    const convId = selectedConversationId;
    setActionInFlight(true);
    try {
      const updated = await apiClient.patch<SmsConversation>(
        `/api/admin/sms/conversations/${convId}/contact`,
        { name: cleaned }
      );
      setActiveConv(updated);
      setConversations((prev) => prev.map((c) => (c.id === updated.id ? updated : c)));
      toast.success("Contact name updated.");
    } catch (err: any) {
      toast.error(err?.message || "Failed to update contact name.");
      throw err;
    } finally {
      setActionInFlight(false);
    }
  };

  // Soft-delete active conversation thread
  const handleDeleteThread = async () => {
    if (!selectedConversationId || actionInFlight) return;
    const convId = selectedConversationId;
    setActionInFlight(true);
    try {
      await apiClient.delete(`/api/admin/sms/conversations/${convId}`);
      toast.success("Conversation deleted.");
      selectConversation(null);
      setConversations((prev) => prev.filter((c) => c.id !== convId));
    } catch (err: any) {
      toast.error(err.message || "Failed to delete conversation.");
      throw err;
    } finally {
      setActionInFlight(false);
    }
  };

  // AI Toggle: Takeover / Release
  const handleToggleAi = async () => {
    if (!selectedConversationId || !activeConv || actionInFlight) return;
    const convId = selectedConversationId;
    const isAiActive = activeConv.state === "auto-reply" && activeConv.ai_enabled;

    setActionInFlight(true);
    try {
      const endpoint = isAiActive ? "takeover" : "release";
      const updated = await apiClient.post<SmsConversation>(
        `/api/admin/sms/conversations/${convId}/${endpoint}`,
        {}
      );
      setActiveConv(updated);
      setConversations((prev) => prev.map((c) => (c.id === updated.id ? updated : c)));
      toast.success(isAiActive ? "Human takeover active (AI paused)." : "Conversation released to AI auto-reply.");
      loadMessages(convId);
    } catch (err: any) {
      toast.error(err.message || "Failed to change AI state.");
    } finally {
      setActionInFlight(false);
    }
  };

  // Pin / Unpin
  const handleTogglePin = async () => {
    if (!selectedConversationId || !activeConv || actionInFlight) return;
    const convId = selectedConversationId;
    const newPinned = !activeConv.is_pinned;
    setActionInFlight(true);
    try {
      const updated = await apiClient.patch<SmsConversation>(
        `/api/admin/sms/conversations/${convId}/controls`,
        { is_pinned: newPinned }
      );
      setActiveConv(updated);
      setConversations((prev) => prev.map((c) => (c.id === updated.id ? updated : c)));
      toast.success(newPinned ? "Thread pinned to top." : "Thread unpinned.");
    } catch (err: any) {
      toast.error(err.message || "Failed to update pin state.");
    } finally {
      setActionInFlight(false);
    }
  };

  // Block / Unblock
  const handleToggleBlock = async () => {
    if (!selectedConversationId || !activeConv || actionInFlight) return;
    const convId = selectedConversationId;
    const newBlocked = !activeConv.is_blocked;
    setActionInFlight(true);
    try {
      const updated = await apiClient.patch<SmsConversation>(
        `/api/admin/sms/conversations/${convId}/controls`,
        { is_blocked: newBlocked }
      );
      setActiveConv(updated);
      setConversations((prev) => prev.map((c) => (c.id === updated.id ? updated : c)));
      toast.success(newBlocked ? "Contact blocked and auto-reply paused." : "Contact unblocked.");
    } catch (err: any) {
      toast.error(err.message || "Failed to update block state.");
    } finally {
      setActionInFlight(false);
    }
  };

  // Draft Approve / Discard / Edit
  const handleApproveDraft = async (msgId: string | number) => {
    if (!selectedConversationId || actionInFlight) return;
    setActionInFlight(true);
    try {
      await apiClient.post(`/api/admin/sms/conversations/messages/${msgId}/approve`);
      toast.success("Draft approved and queued for delivery.");
      loadMessages(selectedConversationId);
    } catch (err: any) {
      toast.error(err.message || "Failed to approve draft.");
    } finally {
      setActionInFlight(false);
    }
  };

  const handleDiscardDraft = async (msgId: string | number) => {
    if (!selectedConversationId || actionInFlight) return;
    setActionInFlight(true);
    try {
      await apiClient.post(`/api/admin/sms/conversations/messages/${msgId}/discard`);
      toast.success("Draft discarded.");
      loadMessages(selectedConversationId);
    } catch (err: any) {
      toast.error(err.message || "Failed to discard draft.");
    } finally {
      setActionInFlight(false);
    }
  };

  const handleSendEditedDraft = async (msgId: string | number, text: string) => {
    if (!selectedConversationId || !text.trim() || actionInFlight) return;
    setActionInFlight(true);
    try {
      await apiClient.post(`/api/admin/sms/conversations/drafts/${msgId}/review`, {
        action: "approve",
        text: text.trim(),
      });
      toast.success("Edited draft sent to customer.");
      loadMessages(selectedConversationId);
    } catch (err: any) {
      toast.error(err.message || "Failed to send edited draft.");
    } finally {
      setActionInFlight(false);
    }
  };

  // Submit AI Correction
  const handleSubmitCorrection = async (
    target: { messageId: string | number; text: string },
    reason: string,
    correctedWording?: string
  ) => {
    if (!selectedConversationId || !target || !reason.trim()) return;
    try {
      await apiClient.post(`/api/admin/sms/conversations/${selectedConversationId}/corrections`, {
        message_id: target.messageId,
        reason: reason.trim(),
        corrected_wording: correctedWording?.trim() || undefined,
        contains_dynamic_facts: false,
      });
      toast.success("AI correction evidence recorded.");
    } catch (err: any) {
      toast.error(err.message || "Failed to record correction.");
      throw err;
    }
  };

  // Submit Info Request Answer
  const handleSubmitInfoAnswer = async (answer: string) => {
    if (!selectedConversationId || !answer.trim()) return;
    try {
      await apiClient.post(
        `/api/admin/sms/conversations/${selectedConversationId}/answer-info-request`,
        {
          question: infoRequestPrompt || "Customer question",
          answer: answer.trim(),
          reply: answer.trim(),
          category: "faq",
        }
      );
      toast.success("Reply queued and knowledge proposal submitted for review.");
      setHasInfoRequest(false);
      loadMessages(selectedConversationId);
      loadConversations();
    } catch (err: any) {
      toast.error(err.message || "Failed to submit answer to info request.");
      throw err;
    }
  };

  const handleRemoveInfoRequest = async () => {
    if (!selectedConversationId || !activeConv) return;
    if (activeConv.state === "needs-review") {
      try {
        await apiClient.post(`/api/admin/sms/conversations/${selectedConversationId}/review-state/clear`, {});
      } catch {
        // Clear locally regardless
      }
    }
    setHasInfoRequest(false);
    toast.success("Information request dismissed.");
  };

  // Sorted conversations (server-side search handles name, phone, and historical message bodies)
  const filteredConversations = useMemo(() => {
    const q = searchQuery.toLowerCase().trim();
    const serverSynced = q === debouncedSearch.toLowerCase();
    return conversations
      .filter((c) => {
        if (!q || serverSynced) return true;
        const name = (c.client_name || "").toLowerCase();
        const address = c.customer_address.toLowerCase();
        const preview = (c.last_message_preview || "").toLowerCase();
        return name.includes(q) || address.includes(q) || preview.includes(q);
      })
      .sort((a, b) => {
        if (a.is_pinned && !b.is_pinned) return -1;
        if (!a.is_pinned && b.is_pinned) return 1;
        return new Date(b.last_activity_at).getTime() - new Date(a.last_activity_at).getTime();
      });
  }, [conversations, searchQuery, debouncedSearch]);

  const isAiActive = Boolean(activeConv?.ai_enabled && activeConv?.state === "auto-reply");

  // Get Initials for Avatar
  const getInitials = (c: SmsConversation) => {
    if (c.client_name && c.client_name.trim()) {
      const parts = c.client_name.trim().split(/\s+/);
      if (parts.length >= 2) return `${parts[0][0]}${parts[1][0]}`.toUpperCase();
      return parts[0].slice(0, 2).toUpperCase();
    }
    const clean = c.customer_address.replace(/\D/g, "");
    return clean ? clean.slice(-2) : "SMS";
  };

  // Map TimelineItems to ThreadMessages for AssistantThreadPanel
  const threadMessages: ThreadMessage[] = useMemo(() => {
    return messages.map((m) => {
      const isOutbound = m.direction === "outbound";
      const authorType = m.author_type === "ai" ? "ai" : m.author_type === "staff" ? "staff" : "customer";
      return {
        id: m.id,
        kind: m.kind,
        direction: isOutbound ? "outbound" : "inbound",
        authorType,
        body: m.body || "",
        status: m.status as any,
        errorMessage: m.error_message ?? null,
        occurredAt: m.occurred_at,
        meta: m.meta,
        attachments: m.attachments || undefined,
      };
    });
  }, [messages]);

  const internalNotes = useMemo(
    () => messages.filter((m) => m.kind === "internal_note"),
    [messages]
  );

  const activeStatePresentation = useMemo(
    () => (activeConv ? conversationStatePresentation(activeConv) : null),
    [activeConv]
  );

  const bookingUrl = activeConv
    ? activeConv.booking_id
      ? `/admin/bookings?booking_id=${activeConv.booking_id}`
      : activeConv.client_id
        ? `/admin/bookings?client_id=${activeConv.client_id}&phone=${encodeURIComponent(
            activeConv.customer_address
          )}`
        : `/admin/bookings?phone=${encodeURIComponent(activeConv.customer_address || "")}`
    : null;

  return (
    <div className="flex-1 w-full flex flex-col overflow-hidden bg-background text-foreground">
      {/* Centered Mobile Card Layout */}
      <div className="mx-auto flex h-full w-full max-w-3xl flex-col bg-card text-card-foreground border-x border-border shadow-md relative overflow-hidden">
        {selectedConversationId === null ? (
          <>
            {/* List Header */}
            <header className="flex flex-col gap-2 border-b border-border bg-card px-3 py-2 shrink-0">
              <div className="flex items-center justify-between gap-2">
                {/* Search Bar Input */}
                <div className="relative flex-1">
                  <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-muted-foreground" />
                  <input
                    type="text"
                    placeholder="Search conversations..."
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    className="w-full rounded-full border border-border bg-muted/60 dark:bg-muted/30 py-1 pl-8 pr-7 text-xs text-foreground placeholder:text-muted-foreground focus:border-indigo-500 focus:bg-card focus:outline-none"
                  />
                  {searchQuery && (
                    <button
                      type="button"
                      onClick={() => setSearchQuery("")}
                      className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  )}
                </div>

                {/* Global Catch-up Button */}
                <button
                  type="button"
                  onClick={handleCatchUp}
                  disabled={refreshing}
                  title="Process oldest unanswered conversation via AI Catch-up"
                  className="flex items-center gap-1 rounded-full border border-border bg-muted/40 hover:bg-muted px-2 py-1 text-xs font-semibold text-foreground active:scale-95 transition-all shrink-0 cursor-pointer"
                >
                  <RefreshCw className={`h-3.5 w-3.5 text-indigo-500 ${refreshing ? "animate-spin" : ""}`} />
                  <span className="hidden sm:inline">Catch-up</span>
                </button>

                {/* Global AI Toggle Pill */}
                <button
                  type="button"
                  disabled={aiTogglesSaving}
                  onClick={() => void handleToggleGlobalAi()}
                  className={`flex items-center gap-1.5 rounded-full px-2 py-1 text-xs font-bold transition-all shrink-0 cursor-pointer border disabled:opacity-60 ${
                    globalAiActive
                      ? "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/30"
                      : "bg-muted text-muted-foreground border-border"
                  }`}
                >
                  <span
                    className={`h-2 w-2 rounded-full ${globalAiActive ? "bg-emerald-500 animate-pulse" : "bg-muted-foreground/50"}`}
                  />
                  <span>{globalAiActive ? "AI On" : "AI Off"}</span>
                </button>

                {/* Global Train Toggle Pill */}
                <button
                  type="button"
                  disabled={aiTogglesSaving}
                  onClick={() => void handleToggleTrainingMode()}
                  className={`flex items-center gap-1.5 rounded-full px-2 py-1 text-xs font-bold transition-all shrink-0 cursor-pointer border disabled:opacity-60 ${
                    globalTrainActive
                      ? "bg-violet-500/10 text-violet-600 dark:text-violet-400 border-violet-500/30"
                      : "bg-muted text-muted-foreground border-border"
                  }`}
                >
                  <BrainCircuit className="h-3.5 w-3.5" />
                  <span className="hidden sm:inline">Train</span>
                </button>
              </div>
            </header>

            {/* THREAD LIST */}
            <div className="flex-1 overflow-y-auto divide-y divide-border bg-card">
              {loading ? (
                <div className="p-8 text-center text-xs text-muted-foreground">Loading conversations...</div>
              ) : filteredConversations.length === 0 ? (
                <div className="flex flex-col items-center justify-center p-12 text-center text-muted-foreground space-y-2">
                  <MessageSquare className="h-10 w-10 text-muted-foreground/40" />
                  <p className="text-xs">No conversations matching your search.</p>
                </div>
              ) : (
                filteredConversations.map((conv) => {
                  const initials = getInitials(conv);
                  const hasDraft = conv.needs_review || conv.state === "needs-review";
                  const hasArrived = Boolean(conv.arrival_id);

                  return (
                    <button
                      key={conv.id}
                      type="button"
                      onClick={() => selectConversation(conv.id)}
                      className="w-full flex items-start gap-3 p-3.5 text-left hover:bg-muted/50 transition-colors cursor-pointer group"
                    >
                      {/* Gradient Avatar */}
                      {showMessageAvatars && (
                        <div className="h-11 w-11 shrink-0 rounded-full bg-gradient-to-tr from-indigo-500 to-violet-600 text-white font-bold flex items-center justify-center text-sm shadow-sm">
                          {initials}
                        </div>
                      )}

                      {/* Thread Info */}
                      <div className="flex-1 min-w-0">
                        <div className="flex items-center justify-between gap-1">
                          <div className="flex items-center gap-1.5 truncate">
                            {conv.is_pinned && <Pin className="h-3 w-3 text-amber-500 fill-amber-500 shrink-0" />}
                            <span className="font-semibold text-xs text-foreground truncate">
                              {conv.client_name || conv.customer_address}
                            </span>
                          </div>
                          <span className="text-[10px] text-muted-foreground shrink-0 font-medium">
                            {new Date(conv.last_activity_at).toLocaleTimeString([], {
                              hour: "2-digit",
                              minute: "2-digit",
                            })}
                          </span>
                        </div>

                        {/* Preview Snippet */}
                        <p className="text-[11px] text-muted-foreground truncate mt-0.5 line-clamp-1">
                          {conv.last_message_preview || "No message history"}
                        </p>

                        {/* Badges Row */}
                        <div className="flex items-center justify-between gap-1 mt-1.5">
                          <div className="flex items-center gap-1 flex-wrap">
                            <span className="bg-muted text-muted-foreground border border-border text-[9.5px] font-semibold px-1.5 py-0.5 rounded">
                              SMS
                            </span>
                            {hasArrived && (
                              <span className="bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30 text-[9.5px] font-bold px-1.5 py-0.5 rounded">
                                Arrived
                              </span>
                            )}
                            {hasDraft && (
                              <span className="bg-amber-500/10 text-amber-600 dark:text-amber-400 border border-amber-500/30 text-[9.5px] font-bold px-1.5 py-0.5 rounded">
                                Draft
                              </span>
                            )}
                            {conv.is_blocked && (
                              <span className="bg-red-500/10 text-red-600 dark:text-red-400 border border-red-500/30 text-[9.5px] font-bold px-1.5 py-0.5 rounded">
                                Blocked
                              </span>
                            )}
                            {conv.is_opted_out && (
                              <span className="bg-orange-500/10 text-orange-700 dark:text-orange-400 border border-orange-500/30 text-[9.5px] font-bold px-1.5 py-0.5 rounded">
                                Opted-Out
                              </span>
                            )}
                          </div>

                          {/* Unread Pill */}
                          {conv.unread_count > 0 && (
                            <span className="bg-emerald-500 text-white rounded-full text-[10px] font-bold px-2 py-0.2 min-w-[18px] text-center">
                              {conv.unread_count}
                            </span>
                          )}
                        </div>
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </>
        ) : (
          /* Active Thread Workspace + Client Context & Internal Notes Drawer */
          <div className="flex flex-1 min-h-0 flex-col overflow-hidden">
            {activeConv && (
              <div className="flex items-center justify-between gap-2 border-b border-border/80 bg-muted/30 px-3 py-1.5 shrink-0">
                <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
                  <span className="text-[11px] font-mono text-muted-foreground truncate">
                    {activeConv.customer_address}
                  </span>
                  {activeStatePresentation && (
                    <Badge variant="outline" className="text-[9.5px] px-1.5 py-0 h-4">
                      {activeStatePresentation.label}
                    </Badge>
                  )}
                  {activeConv.booking_id && (
                    <Badge variant="outline" className="text-[9.5px] px-1.5 py-0 h-4 border-blue-500/30 text-blue-700 dark:text-blue-400 bg-blue-500/5">
                      Booking #{activeConv.booking_id}
                    </Badge>
                  )}
                  {activeConv.arrival_id && (
                    <Badge variant="outline" className="text-[9.5px] px-1.5 py-0 h-4 border-emerald-500/30 text-emerald-700 dark:text-emerald-400 bg-emerald-500/5">
                      Arrival #{activeConv.arrival_id}
                    </Badge>
                  )}
                </div>

                <Sheet open={notesDrawerOpen} onOpenChange={setNotesDrawerOpen}>
                  <SheetTrigger asChild>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      data-testid="client-context-notes-trigger"
                      className="h-7 px-2.5 text-[11px] gap-1.5 shrink-0"
                    >
                      <NotebookPen className="h-3.5 w-3.5 text-primary" />
                      <span>Context & Notes</span>
                      <Badge variant="secondary" className="text-[9.5px] px-1.5 py-0 h-4 font-mono">
                        {internalNotes.length}
                      </Badge>
                    </Button>
                  </SheetTrigger>
                  <SheetContent side="right" className="w-full sm:max-w-md p-0 flex flex-col">
                    <SheetHeader className="p-3 border-b bg-card shrink-0">
                      <SheetTitle className="flex items-center justify-between gap-2 text-xs font-semibold pr-6">
                        <span className="flex items-center gap-1.5">
                          <NotebookPen className="h-3.5 w-3.5 text-muted-foreground" />
                          Client Context & Internal Notes
                        </span>
                        <Badge variant="outline" className="text-[10px] px-1.5 py-0 font-medium">
                          {internalNotes.length} note{internalNotes.length === 1 ? "" : "s"}
                        </Badge>
                      </SheetTitle>
                    </SheetHeader>

                    <ScrollArea className="flex-1 p-3 bg-muted/10">
                      <div className="space-y-3">
                        {/* 1. Client Profile Card */}
                        <div className="rounded-lg border bg-card p-3 shadow-2xs space-y-2.5">
                          <div className="flex items-start justify-between gap-1">
                            <div className="min-w-0 flex-1">
                              <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">
                                Client Profile
                              </div>
                              <div className="font-bold text-xs text-foreground truncate mt-0.5">
                                {activeConv.client_name || "Unlinked Client"}
                              </div>
                              <div className="text-[11px] font-mono text-muted-foreground mt-0.5">
                                {activeConv.customer_address}
                              </div>
                            </div>
                            {activeConv.client_id && (
                              <Button size="xs" variant="ghost" className="h-6 px-1.5 text-[10px] text-primary" asChild>
                                <a href={`/admin/clients?client_id=${activeConv.client_id}`}>
                                  Profile <ChevronRight className="w-3 h-3 ml-0.5" />
                                </a>
                              </Button>
                            )}
                          </div>

                          <div className="flex flex-wrap gap-1 pt-1.5 border-t border-border/50">
                            <Badge variant="secondary" className="text-[9px] px-1.5 py-0">
                              Provider #{activeConv.provider_id}
                            </Badge>
                            <Badge variant="outline" className="text-[9px] px-1.5 py-0">
                              Line #{activeConv.sms_account_id}
                            </Badge>
                            {activeConv.client_id && (
                              <Badge variant="outline" className="text-[9px] px-1.5 py-0">
                                Client #{activeConv.client_id}
                              </Badge>
                            )}
                            {activeStatePresentation && (
                              <Badge variant="outline" className="text-[9px] px-1.5 py-0 text-muted-foreground">
                                {activeStatePresentation.label}
                              </Badge>
                            )}
                          </div>
                        </div>

                        {/* 2. Active Booking / Arrival Context */}
                        {(activeConv.booking_id || activeConv.arrival_id || activeConv.priority || activeConv.sla_due_at) && (
                          <div className="rounded-lg border bg-card p-3 shadow-2xs space-y-2">
                            <div className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">
                              Operations Context
                            </div>

                            {activeConv.booking_id && (
                              <div className="flex items-center justify-between text-xs p-2 rounded-md bg-blue-500/5 border border-blue-500/20">
                                <div className="flex items-center gap-1.5 text-blue-700 dark:text-blue-400">
                                  <CalendarDays className="w-3.5 h-3.5 shrink-0" />
                                  <span className="font-semibold text-xs">Booking #{activeConv.booking_id}</span>
                                </div>
                                <Button size="xs" variant="ghost" className="h-5 px-1.5 text-[10px] text-blue-700 dark:text-blue-400 hover:text-blue-800" asChild>
                                  <a href={`/admin/bookings?booking_id=${activeConv.booking_id}`}>
                                    View <ChevronRight className="w-3 h-3 ml-0.5" />
                                  </a>
                                </Button>
                              </div>
                            )}

                            {activeConv.arrival_id && (
                              <div className="flex items-center justify-between text-xs p-2 rounded-md bg-emerald-500/5 border border-emerald-500/20">
                                <div className="flex items-center gap-1.5 text-emerald-700 dark:text-emerald-400">
                                  <UserRound className="w-3.5 h-3.5 shrink-0" />
                                  <span className="font-semibold text-xs">Arrival #{activeConv.arrival_id}</span>
                                </div>
                                {onNavigate && (
                                  <Button
                                    size="xs"
                                    variant="ghost"
                                    className="h-5 px-1.5 text-[10px] text-emerald-700 dark:text-emerald-400 hover:text-emerald-800"
                                    onClick={() => {
                                      setNotesDrawerOpen(false);
                                      onNavigate("arrivals");
                                    }}
                                  >
                                    Lobby <ChevronRight className="w-3 h-3 ml-0.5" />
                                  </Button>
                                )}
                              </div>
                            )}

                            <div className="flex flex-wrap gap-1 pt-0.5">
                              {activeConv.priority && activeConv.priority !== "normal" && (
                                <Badge variant="outline" className="text-[9px] px-1.5 py-0 border-orange-500/30 text-orange-700 bg-orange-500/10 gap-0.5">
                                  <Flag className="size-2.5" /> Priority: {activeConv.priority}
                                </Badge>
                              )}
                              {activeConv.sla_due_at && (
                                <Badge variant="outline" className="text-[9px] px-1.5 py-0 gap-0.5">
                                  <Clock3 className="size-2.5" /> Due {new Date(activeConv.sla_due_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
                                </Badge>
                              )}
                            </div>
                          </div>
                        )}

                        {/* 3. Internal Notes Stream */}
                        <div className="space-y-2">
                          <div className="flex items-center justify-between">
                            <span className="text-[10px] font-semibold text-muted-foreground uppercase tracking-wider">
                              Internal Notes Stream
                            </span>
                            <span className="text-[10px] text-muted-foreground font-mono">{internalNotes.length} total</span>
                          </div>

                          {internalNotes.length === 0 ? (
                            <div className="text-center py-6 px-3 rounded-lg border border-dashed text-xs text-muted-foreground bg-muted/20">
                              No internal notes yet. Keep track of customer triage details here.
                            </div>
                          ) : (
                            <div className="space-y-2">
                              {internalNotes.map((note) => (
                                <div key={note.id} className="bg-card p-2.5 rounded-lg border shadow-2xs space-y-1">
                                  <div className="flex justify-between items-center text-[10px] text-muted-foreground">
                                    <span className="font-semibold text-foreground">
                                      {note.author_id ? `Staff #${note.author_id}` : (note.author_type || "Staff")}
                                    </span>
                                    <time className="text-[10px] text-muted-foreground">
                                      {new Date(note.occurred_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
                                    </time>
                                  </div>
                                  <p className="text-xs text-foreground whitespace-pre-wrap leading-relaxed">{note.body}</p>
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      </div>
                    </ScrollArea>

                    {/* 4. Inline Note Composer */}
                    <div className="p-3 border-t bg-card space-y-2 shrink-0">
                      <Textarea
                        value={noteText}
                        onChange={(e) => setNoteText(e.target.value)}
                        onKeyDown={(e) => {
                          if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                            e.preventDefault();
                            void handleSubmitNote();
                          }
                        }}
                        placeholder="Add internal agent note... (Ctrl+Enter to save)"
                        rows={2}
                        maxLength={4000}
                        className="min-h-[52px] text-xs resize-none bg-background text-foreground"
                        disabled={submittingNote}
                      />
                      <Button
                        type="button"
                        size="xs"
                        disabled={!noteText.trim() || submittingNote}
                        onClick={() => void handleSubmitNote()}
                        className="w-full h-7 text-xs font-semibold gap-1 bg-slate-800 hover:bg-slate-900 text-white dark:bg-slate-700 dark:hover:bg-slate-600 transition-colors"
                      >
                        <Plus className="w-3.5 h-3.5" />
                        {submittingNote ? "Adding Note..." : "Add Note"}
                      </Button>
                    </div>
                  </SheetContent>
                </Sheet>
              </div>
            )}

            <div className="flex-1 min-h-0 flex flex-col overflow-hidden">
              <AssistantThreadPanel
                mode="live"
                conversationId={selectedConversationId}
                title={activeConv?.client_name || activeConv?.customer_address || "Conversation"}
                subtitle="SMS · Active Chat"
                isPinned={activeConv?.is_pinned}
                isBlocked={activeConv?.is_blocked}
                isOptedOut={activeConv?.is_opted_out}
                aiActive={isAiActive}
                messages={threadMessages}
                infoRequest={{
                  hasRequest: hasInfoRequest,
                  prompt: infoRequestPrompt,
                }}
                onSubmitInfoAnswer={handleSubmitInfoAnswer}
                onDismissInfoRequest={handleRemoveInfoRequest}
                onSendMessage={handleSend}
                onSendMms={handleSendMms}
                onRetryMessage={handleRetryMessage}
                onDeleteMessage={handleDeleteMessage}
                onRenameContact={handleRenameContact}
                onDeleteThread={handleDeleteThread}
                onToggleAi={handleToggleAi}
                onTogglePin={handleTogglePin}
                onToggleBlock={handleToggleBlock}
                onBack={() => selectConversation(null)}
                onApproveDraft={handleApproveDraft}
                onDiscardDraft={handleDiscardDraft}
                onEditAndSendDraft={handleSendEditedDraft}
                onSubmitCorrection={handleSubmitCorrection}
                bookingUrl={bookingUrl}
                customerName={activeConv?.client_name}
                showMessageAvatars={showMessageAvatars}
                actionInFlight={actionInFlight}
              />
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
