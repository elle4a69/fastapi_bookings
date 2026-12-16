import { useState, useEffect, useRef } from "react";
import {
  ChevronLeft,
  Send,
  Sparkles,
  Bot,
  Zap,
  Calendar,
  Pin,
  PinOff,
  Ban,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
  Flag,
  ImagePlus,
  RotateCcw,
  Trash2,
  Pencil,
  Check,
  X,
} from "lucide-react";
import { toast } from "sonner";
import { authenticatedAdminFetch } from "@/lib/api";
import { QuickToolsSheet } from "./quick-tools-sheet";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from "@/components/ui/dialog";

export interface ThreadAttachment {
  content_type?: string;
  filename?: string;
  size_bytes?: number;
  media_url: string;
}

export interface ThreadMessage {
  id: string | number;
  kind?: "message" | "internal_note" | "event";
  direction: "inbound" | "outbound";
  authorType: "customer" | "ai" | "staff";
  authorName?: string;
  body: string;
  status?:
    | "draft"
    | "queued"
    | "sending"
    | "pending"
    | "sent"
    | "delivered"
    | "stalled"
    | "failed"
    | "cancelled"
    | "received"
    | "discarded";
  errorMessage?: string | null;
  occurredAt: string;
  meta?: Record<string, unknown>;
  attachments?: ThreadAttachment[];
}

function formatOutboundStatusLabel(status?: ThreadMessage["status"]): string {
  switch (status) {
    case "queued":
      return "Queued";
    case "sending":
      return "Sending";
    case "pending":
      return "Pending";
    case "sent":
      return "Sent";
    case "delivered":
      return "Delivered";
    case "stalled":
      return "Stalled";
    case "failed":
      return "Failed";
    case "cancelled":
      return "Cancelled";
    default:
      return status ? status.charAt(0).toUpperCase() + status.slice(1) : "Queued";
  }
}

function AuthenticatedMmsImage({ mediaUrl, alt }: { mediaUrl: string; alt?: string }) {
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let active = true;
    let createdUrl: string | null = null;

    const load = async () => {
      try {
        const res = await authenticatedAdminFetch(mediaUrl);
        if (!res.ok) {
          if (active) setFailed(true);
          return;
        }
        const blob = await res.blob();
        createdUrl = URL.createObjectURL(blob);
        if (active) {
          setObjectUrl(createdUrl);
        } else {
          URL.revokeObjectURL(createdUrl);
        }
      } catch {
        if (active) setFailed(true);
      }
    };

    load();
    return () => {
      active = false;
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
      }
    };
  }, [mediaUrl]);

  if (failed) {
    return (
      <div className="mt-1.5 rounded border border-border/60 bg-muted/40 px-2 py-1 text-[11px] text-muted-foreground">
        [Image unavailable]
      </div>
    );
  }
  if (!objectUrl) {
    return (
      <div className="mt-1.5 h-24 w-36 animate-pulse rounded-md bg-muted/40" />
    );
  }
  return (
    <img
      src={objectUrl}
      alt={alt || "MMS attachment"}
      className="mt-1.5 max-h-56 max-w-full rounded-lg border border-black/10 object-contain"
    />
  );
}

export interface AssistantThreadPanelProps {
  mode: "live" | "bootcamp";
  showBottomToolbar?: boolean;
  conversationId: string | number;
  title: string;
  subtitle?: string;
  isPinned?: boolean;
  isBlocked?: boolean;
  isOptedOut?: boolean;
  aiActive?: boolean;
  statusBadge?: string;
  messages: ThreadMessage[];
  infoRequest?: {
    hasRequest: boolean;
    prompt: string;
  };
  onSubmitInfoAnswer?: (answer: string) => Promise<void>;
  onDismissInfoRequest?: () => Promise<void>;
  onSendMessage: (text: string) => Promise<void>;
  onSendMms?: (file: File, caption: string) => Promise<void>;
  onRetryMessage?: (msgId: string | number) => Promise<void>;
  onDeleteMessage?: (msgId: string | number) => Promise<void>;
  onRenameContact?: (name: string) => Promise<void>;
  onDeleteThread?: () => Promise<void>;
  onToggleAi?: () => Promise<void>;
  onTogglePin?: () => Promise<void>;
  onToggleBlock?: () => Promise<void>;
  onBack?: () => void;
  onApproveDraft?: (msgId: string | number) => Promise<void>;
  onDiscardDraft?: (msgId: string | number) => Promise<void>;
  onEditAndSendDraft?: (msgId: string | number, text: string) => Promise<void>;
  onSubmitCorrection: (
    target: { messageId: string | number; text: string },
    reason: string,
    correctedWording?: string
  ) => Promise<void>;
  bookingUrl?: string | null;
  customerName?: string;
  showMessageAvatars?: boolean;
  actionInFlight?: boolean;
  isGenerating?: boolean;
}

function formatOccurredAt(raw: string): string {
  if (!raw) return "";
  const d = new Date(raw);
  if (isNaN(d.getTime())) return raw;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function AssistantThreadPanel({
  mode = "live",
  showBottomToolbar = mode !== "bootcamp",
  conversationId,
  title,
  subtitle,
  isPinned = false,
  isBlocked = false,
  isOptedOut = false,
  aiActive = true,
  statusBadge,
  messages,
  infoRequest,
  onSubmitInfoAnswer,
  onDismissInfoRequest,
  onSendMessage,
  onSendMms,
  onRetryMessage,
  onDeleteMessage,
  onRenameContact,
  onDeleteThread,
  onToggleAi,
  onTogglePin,
  onToggleBlock,
  onBack,
  onApproveDraft,
  onDiscardDraft,
  onEditAndSendDraft,
  onSubmitCorrection,
  bookingUrl,
  customerName,
  showMessageAvatars = true,
  actionInFlight = false,
  isGenerating = false,
}: AssistantThreadPanelProps) {
  // Composer State
  const [composeText, setComposeText] = useState("");
  const [isSending, setIsSending] = useState(false);
  const [uploadingMms, setUploadingMms] = useState(false);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [deletingThread, setDeletingThread] = useState(false);
  const [deleteMessageTarget, setDeleteMessageTarget] = useState<string | number | null>(null);
  const [deletingMessage, setDeletingMessage] = useState(false);
  const [editingName, setEditingName] = useState(false);
  const [nameDraft, setNameDraft] = useState("");
  const [savingName, setSavingName] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  // Quick Tools Sheet State
  const [showQuickTools, setShowQuickTools] = useState(false);

  // AI Draft Inline Editing
  const [editingDraftId, setEditingDraftId] = useState<string | number | null>(null);
  const [editingDraftBody, setEditingDraftBody] = useState("");

  // AI Response Correction Dialog State
  const [correctionTarget, setCorrectionTarget] = useState<{
    messageId: string | number;
    text: string;
  } | null>(null);
  const [correctionReason, setCorrectionReason] = useState("");
  const [correctedWording, setCorrectedWording] = useState("");
  const [submittingCorrection, setSubmittingCorrection] = useState(false);

  // Information Request Accordion State
  const [infoAccordionOpen, setInfoAccordionOpen] = useState(true);
  const [infoStaffAnswer, setInfoStaffAnswer] = useState("");
  const [submittingInfoAnswer, setSubmittingInfoAnswer] = useState(false);

  // Reset thread-local inputs on conversation switch
  useEffect(() => {
    setComposeText("");
    setEditingDraftId(null);
    setEditingDraftBody("");
    setInfoStaffAnswer("");
    setCorrectionTarget(null);
    setDeleteMessageTarget(null);
    setEditingName(false);
    setNameDraft("");
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
    }
  }, [conversationId]);

  // Auto-scroll on new messages or generation change
  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, isGenerating]);

  // Adjust auto-expanding textarea
  const handleComposeChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setComposeText(e.target.value);
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
      textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 128)}px`;
    }
  };

  // Dispatch manual message
  const handleSend = async () => {
    const textToSend = composeText.trim();
    if (!textToSend || isBlocked || isSending || actionInFlight) return;

    setIsSending(true);
    setComposeText("");
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
    }

    try {
      await onSendMessage(textToSend);
    } catch {
      // Restore input text if send failed
      setComposeText(textToSend);
    } finally {
      setIsSending(false);
    }
  };

  // Dispatch manual MMS photo
  const handleMmsFileSelected = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (!file || !onSendMms || isBlocked || uploadingMms) return;
    if (file.size > 5 * 1024 * 1024) {
      toast.error("MMS image must be no larger than 5 MB.");
      return;
    }
    const caption = composeText.trim();
    setUploadingMms(true);
    try {
      await onSendMms(file, caption);
      if (caption) {
        setComposeText("");
        if (textareaRef.current) {
          textareaRef.current.style.height = "auto";
        }
      }
    } catch {
      // Error toast already shown by handler
    } finally {
      setUploadingMms(false);
    }
  };

  // Confirm delete single message
  const handleConfirmDeleteMessage = async () => {
    if (deleteMessageTarget === null || !onDeleteMessage || deletingMessage) return;
    setDeletingMessage(true);
    try {
      await onDeleteMessage(deleteMessageTarget);
      setDeleteMessageTarget(null);
    } catch {
      // Error toast shown by handler
    } finally {
      setDeletingMessage(false);
    }
  };

  // Save inline contact name rename
  const handleSaveContactName = async () => {
    const cleaned = nameDraft.trim();
    if (!cleaned || !onRenameContact || savingName) return;
    setSavingName(true);
    try {
      await onRenameContact(cleaned);
      setEditingName(false);
    } catch {
      // Error toast shown by handler
    } finally {
      setSavingName(false);
    }
  };

  // Confirm soft-delete thread
  const handleConfirmDeleteThread = async () => {
    if (!onDeleteThread || deletingThread) return;
    setDeletingThread(true);
    try {
      await onDeleteThread();
      setConfirmDeleteOpen(false);
    } catch {
      // Error toast shown by handler
    } finally {
      setDeletingThread(false);
    }
  };

  // Information Request Actions
  const handleInfoSubmit = async () => {
    if (!infoStaffAnswer.trim() || submittingInfoAnswer || !onSubmitInfoAnswer) return;
    setSubmittingInfoAnswer(true);
    try {
      await onSubmitInfoAnswer(infoStaffAnswer.trim());
      setInfoStaffAnswer("");
    } catch (err: any) {
      toast.error(err.message || "Failed to submit information answer.");
    } finally {
      setSubmittingInfoAnswer(false);
    }
  };

  const handleInfoDismiss = async () => {
    if (!onDismissInfoRequest) return;
    try {
      await onDismissInfoRequest();
      setInfoStaffAnswer("");
    } catch (err: any) {
      toast.error(err.message || "Failed to dismiss request.");
    }
  };

  // Draft Moderation Actions
  const handleApproveDraft = async (msgId: string | number) => {
    if (actionInFlight || !onApproveDraft) return;
    try {
      await onApproveDraft(msgId);
    } catch (err: any) {
      toast.error(err.message || "Failed to approve draft.");
    }
  };

  const handleDiscardDraft = async (msgId: string | number) => {
    if (actionInFlight || !onDiscardDraft) return;
    try {
      await onDiscardDraft(msgId);
    } catch (err: any) {
      toast.error(err.message || "Failed to discard draft.");
    }
  };

  const handleSendEditedDraft = async (msgId: string | number) => {
    if (!editingDraftBody.trim() || actionInFlight) return;
    try {
      if (onEditAndSendDraft) {
        await onEditAndSendDraft(msgId, editingDraftBody.trim());
      } else if (onApproveDraft) {
        await onApproveDraft(msgId);
      }
      setEditingDraftId(null);
    } catch (err: any) {
      toast.error(err.message || "Failed to send edited draft.");
    }
  };

  // AI Correction Submission
  const handleCorrectionSubmit = async () => {
    if (!correctionTarget || submittingCorrection) return;
    const finalReason = correctionReason.trim() || "Manual response correction";
    const finalWording = correctedWording.trim();
    if (!correctionReason.trim() && !finalWording) return;
    setSubmittingCorrection(true);
    try {
      if (onSubmitCorrection) {
        await onSubmitCorrection(
          correctionTarget,
          finalReason,
          finalWording || undefined
        );
      }
      setCorrectionTarget(null);
      setCorrectionReason("");
      setCorrectedWording("");
    } catch (err: any) {
      toast.error(err.message || "Failed to record correction.");
    } finally {
      setSubmittingCorrection(false);
    }
  };

  const hasInfo = Boolean(infoRequest?.hasRequest);

  return (
    <div className="flex flex-1 flex-col h-full min-h-0 bg-background text-foreground overflow-hidden">
      {/* 1. HEADER BAR */}
      <header className="flex items-center justify-between border-b border-border bg-card px-3 py-2 shrink-0 gap-2">
        <div className="flex items-center gap-2.5 min-w-0 flex-1">
          {/* Round Back Button */}
          {onBack && (
            <button
              type="button"
              onClick={onBack}
              className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-muted text-foreground hover:bg-muted/80 active:scale-95 transition-all cursor-pointer"
              aria-label="Back to conversations"
            >
              <ChevronLeft className="h-5 w-5" />
            </button>
          )}

          {/* Contact Header */}
          <div className="flex flex-col min-w-0">
            <div className="text-[10px] font-bold uppercase tracking-wider text-muted-foreground flex items-center gap-1.5 flex-wrap">
              <span>{subtitle || "SMS · Active Chat"}</span>
              {isPinned && (
                <span className="inline-flex items-center text-amber-600 dark:text-amber-400 font-bold">
                  <Pin className="h-2.5 w-2.5 mr-0.5 fill-amber-500" /> Pinned
                </span>
              )}
              {isBlocked && (
                <span className="inline-flex items-center text-red-600 dark:text-red-400 font-bold">
                  <Ban className="h-2.5 w-2.5 mr-0.5" /> Blocked
                </span>
              )}
              {isOptedOut && (
                <span className="inline-flex items-center rounded bg-orange-500/15 border border-orange-500/30 px-1.5 py-0 text-[9.5px] font-bold text-orange-700 dark:text-orange-400">
                  Opted-Out
                </span>
              )}
              {statusBadge && (
                <span className="inline-flex items-center text-primary font-bold">
                  · {statusBadge}
                </span>
              )}
            </div>
            {editingName ? (
              <div className="flex items-center gap-1 mt-0.5">
                <input
                  type="text"
                  value={nameDraft}
                  onChange={(e) => setNameDraft(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      void handleSaveContactName();
                    } else if (e.key === "Escape") {
                      setEditingName(false);
                    }
                  }}
                  maxLength={160}
                  autoFocus
                  disabled={savingName}
                  placeholder="Contact name..."
                  className="h-6 min-w-0 flex-1 rounded border border-primary/50 bg-background px-2 text-xs font-semibold text-foreground focus:outline-none focus:ring-1 focus:ring-primary"
                />
                <button
                  type="button"
                  onClick={() => void handleSaveContactName()}
                  disabled={!nameDraft.trim() || savingName}
                  aria-label="Save contact name"
                  className="grid h-6 w-6 shrink-0 place-items-center rounded bg-emerald-600 text-white hover:bg-emerald-700 disabled:opacity-50 cursor-pointer"
                >
                  <Check className="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  onClick={() => setEditingName(false)}
                  disabled={savingName}
                  aria-label="Cancel rename"
                  className="grid h-6 w-6 shrink-0 place-items-center rounded border border-border bg-muted text-muted-foreground hover:text-foreground cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            ) : (
              <div className="flex items-center gap-1.5 min-w-0">
                <div className="text-sm font-bold text-foreground truncate">{title || "Conversation"}</div>
                {onRenameContact && (
                  <button
                    type="button"
                    onClick={() => {
                      setNameDraft(customerName || title || "");
                      setEditingName(true);
                    }}
                    title="Edit contact name"
                    aria-label="Edit contact name"
                    className="grid h-5 w-5 shrink-0 place-items-center rounded text-muted-foreground hover:bg-muted hover:text-foreground transition-colors cursor-pointer"
                  >
                    <Pencil className="h-3 w-3" />
                  </button>
                )}
              </div>
            )}
          </div>
        </div>

        {/* Header Right Controls: AI Pill + Optional Delete Thread */}
        <div className="flex items-center gap-1.5 shrink-0">
          {onToggleAi ? (
            <button
              type="button"
              onClick={onToggleAi}
              disabled={actionInFlight}
              className={`flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-bold transition-all cursor-pointer border shrink-0 ${
                aiActive
                  ? "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/30"
                  : "bg-muted text-muted-foreground border-border"
              }`}
            >
              <span
                className={`h-2 w-2 rounded-full ${
                  aiActive ? "bg-emerald-500 animate-pulse" : "bg-muted-foreground/50"
                }`}
              />
              <span>{aiActive ? "AI On" : "AI Off"}</span>
            </button>
          ) : (
            <div
              className={`flex items-center gap-1.5 rounded-full px-3 py-1 text-xs font-bold border shrink-0 ${
                aiActive
                  ? "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border-emerald-500/30"
                  : "bg-muted text-muted-foreground border-border"
              }`}
            >
              <span
                className={`h-2 w-2 rounded-full ${
                  aiActive ? "bg-emerald-500 animate-pulse" : "bg-muted-foreground/50"
                }`}
              />
              <span>{aiActive ? "AI On" : "AI Off"}</span>
            </div>
          )}

          {onDeleteThread && (
            <button
              type="button"
              onClick={() => setConfirmDeleteOpen(true)}
              disabled={actionInFlight || deletingThread}
              title="Delete conversation"
              aria-label="Delete conversation"
              className="grid h-8 w-8 place-items-center rounded-full border border-border bg-muted/40 text-muted-foreground hover:bg-red-500/10 hover:text-red-600 hover:border-red-500/30 transition-colors cursor-pointer disabled:opacity-50"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </header>

      {/* 2. CHAT TIMELINE VIEWPORT WITH ACCORDION & BANNERS */}
      <div className="flex flex-1 flex-col min-h-0 bg-background overflow-hidden">
        {/* Information Request Accordion */}
        {hasInfo && (
          <div className="p-2.5 bg-red-500/10 border-b border-red-500/30 shrink-0">
            <div
              role="button"
              tabIndex={0}
              onClick={() => setInfoAccordionOpen((prev) => !prev)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  setInfoAccordionOpen((prev) => !prev);
                }
              }}
              className="bg-red-700 hover:bg-red-800 text-white text-xs font-black uppercase tracking-wider py-2.5 px-4 rounded-lg cursor-pointer flex justify-between items-center transition-colors shadow-sm"
            >
              <div className="flex items-center gap-2">
                <AlertTriangle className="h-4 w-4" />
                <span>Action Required: Information Request</span>
              </div>
              {infoAccordionOpen ? <ChevronUp className="h-4 w-4" /> : <ChevronDown className="h-4 w-4" />}
            </div>

            {infoAccordionOpen && (
              <div className="mt-2 rounded-lg border border-red-500/30 bg-card p-3 space-y-2.5 shadow-sm text-xs">
                <div>
                  <span className="text-[10px] font-bold uppercase tracking-wider text-red-600 dark:text-red-400 block mb-1">
                    Customer Prompt / Knowledge Gap:
                  </span>
                  <div className="rounded-md bg-red-500/10 p-2 text-foreground border border-red-500/20 font-medium">
                    {infoRequest?.prompt}
                  </div>
                </div>

                <div>
                  <label className="text-[10px] font-bold uppercase tracking-wider text-muted-foreground block mb-1">
                    Staff Ground-Truth Answer (Learned for Future AI Replies):
                  </label>
                  <textarea
                    value={infoStaffAnswer}
                    onChange={(e) => setInfoStaffAnswer(e.target.value)}
                    rows={3}
                    placeholder="Type answer here. This replies to the customer and queues learning for curator review..."
                    className="w-full rounded-md border border-border bg-card dark:bg-muted/30 p-2 text-xs text-foreground placeholder:text-muted-foreground focus:border-red-600 focus:outline-none resize-none"
                  />
                </div>

                <div className="flex items-center justify-end gap-2 pt-1">
                  {onDismissInfoRequest && (
                    <button
                      type="button"
                      onClick={handleInfoDismiss}
                      className="px-3 py-1.5 text-xs font-semibold text-muted-foreground hover:text-foreground bg-card dark:bg-muted/20 border border-border rounded-md hover:bg-muted transition-colors cursor-pointer"
                    >
                      Remove request
                    </button>
                  )}
                  {onSubmitInfoAnswer && (
                    <button
                      type="button"
                      disabled={!infoStaffAnswer.trim() || submittingInfoAnswer}
                      onClick={handleInfoSubmit}
                      className="px-3 py-1.5 text-xs font-bold text-white bg-emerald-600 hover:bg-emerald-700 disabled:opacity-50 rounded-md shadow-xs transition-colors cursor-pointer"
                    >
                      {submittingInfoAnswer ? "Saving..." : "Send reply and save learning"}
                    </button>
                  )}
                </div>
              </div>
            )}
          </div>
        )}

        {/* Blocked Warning Banner */}
        {isBlocked && (
          <div className="bg-red-500/10 border-b border-red-500/30 px-3 py-1.5 text-[11px] text-red-600 dark:text-red-400 flex items-center justify-between shrink-0">
            <div className="flex items-center gap-1.5">
              <Ban className="h-3.5 w-3.5 shrink-0" />
              <span>Contact is blocked. Automated replies and manual outbound SMS are paused.</span>
            </div>
            {onToggleBlock && (
              <button
                type="button"
                onClick={onToggleBlock}
                className="font-bold underline ml-2 shrink-0 cursor-pointer"
              >
                Unblock
              </button>
            )}
          </div>
        )}

        {/* Chat Timeline Viewport */}
        <div className="flex min-h-0 flex-1 flex-col bg-background/60 backdrop-blur-xs overflow-y-auto px-3.5 py-3.5 space-y-3">
          {messages.length === 0 ? (
            <div className="m-auto text-center text-xs text-muted-foreground">
              No messages in this conversation yet.
            </div>
          ) : (
            messages.map((msg) => {
              const isStaff = msg.authorType === "staff" || (msg.direction === "outbound" && msg.authorType !== "ai");
              const isAiSent = msg.authorType === "ai" && msg.direction === "outbound" && msg.status !== "draft";
              const isDraft = msg.status === "draft";
              const isClientArrived =
                msg.kind === "event" &&
                ((msg.meta as any)?.event_type === "client_arrived" ||
                  (msg.body && msg.body.toLowerCase().includes("arrived")));

              // Client Arrived Notification Pill
              if (isClientArrived) {
                return (
                  <div key={msg.id} className="flex justify-center my-1">
                    <div className="border border-emerald-500/30 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 rounded-full px-3 py-1 text-xs font-bold shadow-xs">
                      Client Arrived: {msg.body || "Checked in to reception"}
                    </div>
                  </div>
                );
              }

              // Operational Event / Internal Note
              if (msg.kind === "event" || msg.kind === "internal_note") {
                return (
                  <div
                    key={msg.id}
                    className="mx-auto max-w-[85%] rounded-lg border border-dashed border-border bg-muted/50 px-3 py-1.5 text-center text-[11px] text-muted-foreground"
                  >
                    <span className="font-semibold text-foreground mr-1">
                      {msg.kind === "internal_note" ? "Staff Note:" : "Event:"}
                    </span>
                    <span>{msg.body}</span>
                    <div className="text-[9px] text-muted-foreground/70 mt-0.5 font-mono">
                      {formatOccurredAt(msg.occurredAt)}
                    </div>
                  </div>
                );
              }

              // AI Draft (Unsent / Pending)
              if (isDraft) {
                const isEditing = editingDraftId === msg.id;

                return (
                  <div
                    key={msg.id}
                    className="self-end max-w-[85%] rounded-2xl rounded-br-md border border-primary/40 bg-primary/10 dark:bg-primary/15 backdrop-blur-xs text-foreground shadow-xs px-3.5 py-2.5 space-y-2 ring-1 ring-primary/20"
                  >
                    <div className="flex items-center justify-between text-[11px] font-bold text-primary">
                      <div className="flex items-center gap-1.5">
                        <Sparkles className="h-3.5 w-3.5" />
                        <span>AI draft—not sent</span>
                      </div>
                      <div className="flex items-center gap-1.5 text-[10.5px] text-primary/80 font-normal shrink-0">
                        {msg.occurredAt && <span className="font-mono">{formatOccurredAt(msg.occurredAt)} ·</span>}
                        <span>Pending approval</span>
                      </div>
                    </div>

                    {isEditing ? (
                      <div className="space-y-2">
                        <textarea
                          value={editingDraftBody}
                          onChange={(e) => setEditingDraftBody(e.target.value)}
                          rows={3}
                          className="w-full rounded-md border border-primary/40 bg-card dark:bg-muted/40 p-2 text-xs text-foreground focus:outline-none focus:ring-1 focus:ring-primary resize-none"
                        />
                        <div className="flex items-center justify-end gap-1.5">
                          <button
                            type="button"
                            onClick={() => setEditingDraftId(null)}
                            className="px-2.5 py-1 text-xs font-semibold text-foreground bg-card dark:bg-muted/40 border border-border rounded hover:bg-muted transition-colors cursor-pointer"
                          >
                            Cancel
                          </button>
                          <button
                            type="button"
                            disabled={actionInFlight || !editingDraftBody.trim()}
                            onClick={() => handleSendEditedDraft(msg.id)}
                            className="px-2.5 py-1 text-xs font-bold text-primary-foreground bg-primary hover:bg-primary/90 rounded transition-colors shadow-xs cursor-pointer"
                          >
                            Send
                          </button>
                        </div>
                      </div>
                    ) : (
                      <>
                        <p className="text-[13px] leading-snug whitespace-pre-wrap text-foreground">
                          {msg.body}
                        </p>
                        <div className="flex items-center justify-end gap-1.5 pt-1 border-t border-border">
                          <button
                            type="button"
                            onClick={() => {
                              setEditingDraftId(msg.id);
                              setEditingDraftBody(msg.body || "");
                            }}
                            className="px-2.5 py-1 text-xs font-semibold text-foreground bg-card dark:bg-muted/40 border border-border rounded hover:bg-muted transition-colors cursor-pointer"
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            disabled={actionInFlight}
                            onClick={() => handleDiscardDraft(msg.id)}
                            className="px-2.5 py-1 text-xs font-semibold text-red-600 dark:text-red-400 bg-card dark:bg-muted/40 border border-red-200 dark:border-red-900/60 rounded hover:bg-red-500/10 transition-colors cursor-pointer"
                          >
                            Discard
                          </button>
                          <button
                            type="button"
                            disabled={actionInFlight}
                            onClick={() => handleApproveDraft(msg.id)}
                            className="px-2.5 py-1 text-xs font-bold text-primary-foreground bg-primary hover:bg-primary/90 rounded transition-colors shadow-xs cursor-pointer"
                          >
                            Send
                          </button>
                        </div>
                      </>
                    )}
                  </div>
                );
              }

              // AI Auto-Reply (Sent)
              if (isAiSent) {
                return (
                  <div
                    key={msg.id}
                    className="self-end flex items-end gap-2 max-w-[85%]"
                  >
                    <div className="rounded-2xl rounded-br-md bg-primary text-primary-foreground shadow-md shadow-primary/25 ring-1 ring-primary/30 px-3.5 py-2.5 text-[13px] relative transition-all min-w-0">
                      <div className="flex items-center justify-between gap-2 text-[11px] font-bold text-primary-foreground/90 mb-1">
                        <div className="flex items-center gap-1.5">
                          <span className="relative flex h-2 w-2">
                            <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-primary-foreground/60 opacity-75"></span>
                            <span className="relative inline-flex rounded-full h-2 w-2 bg-primary-foreground"></span>
                          </span>
                          <Bot className="h-3.5 w-3.5 shrink-0" />
                          <span>{msg.authorName || "Tori AI"}</span>
                        </div>
                        <div className="flex items-center gap-1.5 shrink-0 text-[10.5px] font-normal">
                          <span className="font-mono">{formatOccurredAt(msg.occurredAt)}</span>
                          <span
                            className={
                              msg.status === "failed" || msg.status === "stalled"
                                ? "font-semibold text-amber-200"
                                : undefined
                            }
                          >
                            · {formatOutboundStatusLabel(msg.status)}
                          </span>
                          <button
                            type="button"
                            onClick={() => {
                              setCorrectionTarget({ messageId: msg.id, text: msg.body || "" });
                              setCorrectionReason("");
                              setCorrectedWording(msg.body || "");
                            }}
                            title="Flag AI reply for correction"
                            className="text-primary-foreground/80 hover:text-primary-foreground p-0.5 rounded cursor-pointer transition-colors"
                          >
                            <Flag className="h-3 w-3" />
                          </button>
                          {onDeleteMessage && Number(msg.id) > 0 && (
                            <button
                              type="button"
                              onClick={() => setDeleteMessageTarget(msg.id)}
                              disabled={actionInFlight}
                              title="Delete message"
                              aria-label="Delete message"
                              className="text-primary-foreground/75 hover:text-red-200 p-0.5 rounded cursor-pointer transition-colors"
                            >
                              <Trash2 className="h-3 w-3" />
                            </button>
                          )}
                        </div>
                      </div>
                      <p className="leading-snug whitespace-pre-wrap">{msg.body}</p>
                      {msg.attachments?.map((att, idx) => (
                        <AuthenticatedMmsImage
                          key={`${msg.id}-att-${idx}`}
                          mediaUrl={att.media_url}
                          alt={att.filename || "MMS Photo"}
                        />
                      ))}
                      {(msg.status === "failed" || msg.status === "stalled") && (
                        <div className="mt-2 flex items-center justify-between gap-2 rounded-md bg-black/20 px-2 py-1 text-[11px] text-amber-100">
                          <span className="truncate">
                            {msg.errorMessage ||
                              (msg.status === "stalled"
                                ? "Delivery stalled in Android gateway."
                                : "Delivery failed.")}
                          </span>
                          {onRetryMessage && (
                            <button
                              type="button"
                              disabled={actionInFlight}
                              onClick={() => void onRetryMessage(msg.id)}
                              className="inline-flex items-center gap-1 rounded bg-white/15 hover:bg-white/25 px-2 py-0.5 font-semibold text-white shrink-0 cursor-pointer disabled:opacity-50"
                            >
                              <RotateCcw className="h-3 w-3" />
                              Retry
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                    {showMessageAvatars && (
                      <div
                        data-testid="thread-message-avatar"
                        className="h-7 w-7 shrink-0 rounded-full bg-primary/15 border border-primary/30 text-primary flex items-center justify-center"
                        aria-hidden="true"
                      >
                        <Bot className="h-3.5 w-3.5" />
                      </div>
                    )}
                  </div>
                );
              }

              // Staff Manual Reply
              if (isStaff) {
                return (
                  <div
                    key={msg.id}
                    className="self-end flex items-end gap-2 max-w-[85%]"
                  >
                    <div className="rounded-2xl rounded-br-md bg-slate-800 dark:bg-slate-800 text-white shadow-xs px-3.5 py-2.5 text-[13px] ring-1 ring-white/10 min-w-0">
                      <div className="flex items-center justify-between gap-2 text-[10.5px] text-slate-300 dark:text-slate-400 mb-1">
                        <span className="font-semibold">{msg.authorName || "Staff"}</span>
                        <div className="flex items-center gap-1 shrink-0 font-mono">
                          <span>{formatOccurredAt(msg.occurredAt)}</span>
                          <span
                            className={
                              msg.status === "failed"
                                ? "text-red-300 font-semibold"
                                : msg.status === "stalled"
                                  ? "text-amber-300 font-semibold"
                                  : undefined
                            }
                          >
                            · {formatOutboundStatusLabel(msg.status)}
                          </span>
                          {onDeleteMessage && Number(msg.id) > 0 && (
                            <button
                              type="button"
                              onClick={() => setDeleteMessageTarget(msg.id)}
                              disabled={actionInFlight}
                              title="Delete message"
                              aria-label="Delete message"
                              className="text-slate-400 hover:text-red-300 p-0.5 rounded cursor-pointer transition-colors ml-0.5"
                            >
                              <Trash2 className="h-3 w-3" />
                            </button>
                          )}
                        </div>
                      </div>
                      <p className="leading-snug whitespace-pre-wrap">{msg.body}</p>
                      {msg.attachments?.map((att, idx) => (
                        <AuthenticatedMmsImage
                          key={`${msg.id}-att-${idx}`}
                          mediaUrl={att.media_url}
                          alt={att.filename || "MMS Photo"}
                        />
                      ))}
                      {(msg.status === "failed" || msg.status === "stalled") && (
                        <div className="mt-2 flex items-center justify-between gap-2 rounded-md bg-red-950/60 border border-red-400/30 px-2 py-1 text-[11px] text-red-100">
                          <span className="truncate">
                            {msg.errorMessage ||
                              (msg.status === "stalled"
                                ? "Delivery stalled in Android gateway."
                                : "Delivery failed.")}
                          </span>
                          {onRetryMessage && (
                            <button
                              type="button"
                              disabled={actionInFlight}
                              onClick={() => void onRetryMessage(msg.id)}
                              className="inline-flex items-center gap-1 rounded bg-white/15 hover:bg-white/25 px-2 py-0.5 font-semibold text-white shrink-0 cursor-pointer disabled:opacity-50"
                            >
                              <RotateCcw className="h-3 w-3" />
                              Retry
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                    {showMessageAvatars && (
                      <div
                        data-testid="thread-message-avatar"
                        className="h-7 w-7 shrink-0 rounded-full bg-slate-700 text-white text-[10px] font-bold flex items-center justify-center"
                        aria-hidden="true"
                      >
                        {(msg.authorName || "ST").slice(0, 2).toUpperCase()}
                      </div>
                    )}
                  </div>
                );
              }

              // Customer Inbound SMS
              const customerInitials = (msg.authorName || customerName || title || "C")
                .trim()
                .split(/\s+/)
                .slice(0, 2)
                .map((part) => part[0] || "")
                .join("")
                .toUpperCase() || "C";

              return (
                <div
                  key={msg.id}
                  className="self-start flex items-end gap-2 max-w-[85%]"
                >
                  {showMessageAvatars && (
                    <div
                      data-testid="thread-message-avatar"
                      className="h-7 w-7 shrink-0 rounded-full bg-gradient-to-tr from-indigo-500 to-violet-600 text-white text-[10px] font-bold flex items-center justify-center shadow-xs"
                      aria-hidden="true"
                    >
                      {customerInitials}
                    </div>
                  )}
                  <div className="rounded-2xl rounded-bl-md bg-card/90 dark:bg-card/80 backdrop-blur-xs text-foreground border border-border/80 shadow-xs px-3.5 py-2.5 text-[13px] ring-1 ring-black/5 dark:ring-white/5 min-w-0">
                    <div className="flex items-center justify-between gap-2 text-[10.5px] text-muted-foreground mb-1">
                      <span className="font-semibold uppercase tracking-wider text-muted-foreground/90">
                        {msg.authorName || "Customer"}
                      </span>
                      <div className="flex items-center gap-1 shrink-0">
                        <span className="font-mono text-[10px]">
                          {formatOccurredAt(msg.occurredAt)}
                        </span>
                        {onDeleteMessage && Number(msg.id) > 0 && (
                          <button
                            type="button"
                            onClick={() => setDeleteMessageTarget(msg.id)}
                            disabled={actionInFlight}
                            title="Delete message"
                            aria-label="Delete message"
                            className="text-muted-foreground/70 hover:text-red-600 p-0.5 rounded cursor-pointer transition-colors"
                          >
                            <Trash2 className="h-3 w-3" />
                          </button>
                        )}
                      </div>
                    </div>
                    <p className="leading-snug whitespace-pre-wrap">{msg.body}</p>
                  </div>
                </div>
              );
            })
          )}

          {/* Real-time simulation thinking indicator */}
          {isGenerating && (
            <div className="flex items-center gap-2 text-xs text-primary bg-primary/5 rounded-lg border border-primary/20 px-3 py-1.5 shadow-xs max-w-fit">
              <span className="h-2 w-2 rounded-full bg-primary animate-ping" />
              <span className="italic font-medium">Tori is analyzing persona cues and formulating reply...</span>
            </div>
          )}

          <div ref={messagesEndRef} />
        </div>

        {/* 3. COMPOSER & BOTTOM 5-BUTTON TOOLBAR */}
        <div className="border-t border-border bg-card p-2 shrink-0 space-y-1">
          {/* Input Row */}
          <div className="flex items-end gap-2">
            {onSendMms && (
              <>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="image/jpeg,image/png,image/webp"
                  onChange={handleMmsFileSelected}
                  className="hidden"
                />
                <button
                  type="button"
                  onClick={() => fileInputRef.current?.click()}
                  disabled={isBlocked || uploadingMms || isSending}
                  title="Attach MMS photo (JPEG, PNG, WebP up to 5 MB)"
                  aria-label="Attach MMS photo"
                  className="grid h-[38px] w-[38px] shrink-0 place-items-center rounded-full border border-border bg-muted/40 text-muted-foreground hover:bg-muted hover:text-foreground disabled:opacity-40 transition-colors cursor-pointer"
                >
                  <ImagePlus className="h-4 w-4" />
                </button>
              </>
            )}

            <textarea
              ref={textareaRef}
              value={composeText}
              onChange={handleComposeChange}
              onKeyDown={(e) => {
                if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                  e.preventDefault();
                  handleSend();
                }
              }}
              disabled={isBlocked || isSending}
              placeholder={
                isBlocked
                  ? "Contact is blocked."
                  : "Type a message... (Cmd+Enter to send)"
              }
              rows={1}
              className="flex-1 rounded-2xl border border-border bg-card dark:bg-muted/30 px-3.5 py-1.5 text-[13px] max-h-32 min-h-[38px] resize-none text-foreground placeholder:text-muted-foreground focus:border-primary focus:bg-card focus:outline-none leading-snug"
            />

            {/* Circular Green Send Button */}
            <button
              type="button"
              onClick={handleSend}
              disabled={!composeText.trim() || isSending || isBlocked}
              className="grid h-[38px] w-[38px] shrink-0 place-items-center rounded-full bg-emerald-600 text-white shadow-sm active:scale-95 disabled:opacity-40 disabled:pointer-events-none hover:bg-emerald-700 transition-all cursor-pointer"
              aria-label="Send message"
            >
              <Send className="h-3.5 w-3.5" />
            </button>
          </div>

          {/* Bottom 5-Button Toolbar */}
          {showBottomToolbar && (
            <div className="grid grid-cols-5 gap-1 pt-1 pb-1 border-t border-border/60">
              {/* 1. AI On / AI Off */}
              <button
                type="button"
                onClick={onToggleAi}
                disabled={!onToggleAi || actionInFlight}
                className="flex flex-col items-center justify-center py-1.5 px-1 rounded-lg bg-card dark:bg-muted/20 border border-border text-foreground hover:bg-muted transition-colors text-[11px] font-medium cursor-pointer disabled:opacity-50"
              >
                <div className="relative">
                  <Bot
                    className={`h-4 w-4 mb-0.5 ${aiActive ? "text-emerald-500" : "text-muted-foreground"}`}
                  />
                  <span
                    className={`absolute -top-0.5 -right-0.5 w-1.5 h-1.5 rounded-full ${
                      aiActive ? "bg-emerald-500 animate-pulse" : "bg-muted-foreground/50"
                    }`}
                  />
                </div>
                <span
                  className={
                    aiActive
                      ? "text-emerald-600 dark:text-emerald-400 font-bold"
                      : "text-muted-foreground"
                  }
                >
                  {aiActive ? "AI On" : "AI Off"}
                </span>
              </button>

              {/* 2. Tools (QuickToolsSheet) */}
              <button
                type="button"
                onClick={() => setShowQuickTools(true)}
                className="flex flex-col items-center justify-center py-1.5 px-1 rounded-lg bg-card dark:bg-muted/20 border border-border text-foreground hover:bg-muted transition-colors text-[11px] font-medium cursor-pointer"
              >
                <Zap className="h-4 w-4 mb-0.5 text-amber-500" />
                <span>Tools</span>
              </button>

              {/* 3. Booking */}
              {bookingUrl ? (
                <a
                  href={bookingUrl}
                  className="flex flex-col items-center justify-center py-1.5 px-1 rounded-lg bg-card dark:bg-muted/20 border border-border text-foreground hover:bg-muted transition-colors text-[11px] font-medium cursor-pointer"
                >
                  <Calendar className="h-4 w-4 mb-0.5 text-primary" />
                  <span>Booking</span>
                </a>
              ) : (
                <a
                  href="/admin/bookings"
                  className="flex flex-col items-center justify-center py-1.5 px-1 rounded-lg bg-card dark:bg-muted/20 border border-border text-foreground hover:bg-muted transition-colors text-[11px] font-medium cursor-pointer"
                >
                  <Calendar className="h-4 w-4 mb-0.5 text-primary" />
                  <span>Booking</span>
                </a>
              )}

              {/* 4. Pin / Unpin */}
              <button
                type="button"
                onClick={onTogglePin}
                disabled={!onTogglePin || actionInFlight}
                className="flex flex-col items-center justify-center py-1.5 px-1 rounded-lg bg-card dark:bg-muted/20 border border-border text-foreground hover:bg-muted transition-colors text-[11px] font-medium cursor-pointer disabled:opacity-50"
              >
                {isPinned ? (
                  <>
                    <PinOff className="h-4 w-4 mb-0.5 text-amber-500 fill-amber-500/20" />
                    <span className="text-amber-600 dark:text-amber-400 font-semibold">Unpin</span>
                  </>
                ) : (
                  <>
                    <Pin className="h-4 w-4 mb-0.5 text-muted-foreground" />
                    <span>Pin</span>
                  </>
                )}
              </button>

              {/* 5. Block / Unblock */}
              <button
                type="button"
                onClick={onToggleBlock}
                disabled={!onToggleBlock || actionInFlight}
                className="flex flex-col items-center justify-center py-1.5 px-1 rounded-lg bg-card dark:bg-muted/20 border border-border text-foreground hover:bg-muted transition-colors text-[11px] font-medium cursor-pointer disabled:opacity-50"
              >
                <Ban
                  className={`h-4 w-4 mb-0.5 ${
                    isBlocked ? "text-red-500" : "text-muted-foreground"
                  }`}
                />
                <span className={isBlocked ? "text-red-600 dark:text-red-400 font-semibold" : ""}>
                  {isBlocked ? "Unblock" : "Block"}
                </span>
              </button>
            </div>
          )}
        </div>
      </div>

      {/* Quick Tools Sheet */}
      <QuickToolsSheet
        open={showQuickTools}
        onOpenChange={setShowQuickTools}
        onInsert={(text) => {
          setComposeText((prev) => (prev ? `${prev} ${text}` : text));
          if (textareaRef.current) {
            setTimeout(() => {
              if (textareaRef.current) {
                textareaRef.current.style.height = "auto";
                textareaRef.current.style.height = `${Math.min(
                  textareaRef.current.scrollHeight,
                  128
                )}px`;
              }
            }, 0);
          }
        }}
        customerName={customerName}
      />

      {/* AI Correction Flag Dialog */}
      <Dialog
        open={correctionTarget !== null}
        onOpenChange={(open) => {
          if (!open && !submittingCorrection) setCorrectionTarget(null);
        }}
      >
        <DialogContent className="max-w-md bg-card text-card-foreground border-border">
          <DialogHeader>
            <DialogTitle className="text-sm font-bold flex items-center gap-1.5 text-foreground">
              <Flag className="h-4 w-4 text-primary" /> Flag AI Response for Correction
            </DialogTitle>
            <DialogDescription className="text-xs text-muted-foreground">
              Record ground-truth correction evidence to train future assistant responses. Live facts are governed by
              curator review.
            </DialogDescription>
          </DialogHeader>

          <div className="space-y-3 py-2 text-xs">
            <div>
              <span className="font-semibold text-muted-foreground block mb-1">AI Output:</span>
              <p className="p-2 bg-muted/50 rounded border border-border text-foreground text-[11px]">
                {correctionTarget?.text}
              </p>
            </div>

            <div>
              <label className="font-semibold text-foreground block mb-1">
                Correction Reason <span className="text-muted-foreground font-normal">(Optional if ideal wording provided)</span>:
              </label>
              <input
                type="text"
                value={correctionReason}
                onChange={(e) => setCorrectionReason(e.target.value)}
                placeholder="e.g. Quoted outdated prices; wrong weekend hours"
                className="w-full rounded border border-border bg-card dark:bg-muted/30 p-2 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:border-primary focus:ring-1 focus:ring-primary"
              />
            </div>

            <div>
              <label className="font-semibold text-foreground block mb-1">Corrected Ideal Wording (Optional):</label>
              <textarea
                value={correctedWording}
                onChange={(e) => setCorrectedWording(e.target.value)}
                rows={3}
                placeholder="The exact sentence the assistant should have replied..."
                className="w-full rounded border border-border bg-card dark:bg-muted/30 p-2 text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus:border-primary focus:ring-1 focus:ring-primary resize-none"
              />
            </div>
          </div>

          <DialogFooter className="gap-1">
            <button
              type="button"
              onClick={() => setCorrectionTarget(null)}
              className="px-3 py-1.5 text-xs font-semibold text-muted-foreground hover:text-foreground bg-card dark:bg-muted/20 border border-border rounded-md hover:bg-muted transition-colors cursor-pointer"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={(!correctionReason.trim() && !correctedWording.trim()) || submittingCorrection}
              onClick={handleCorrectionSubmit}
              className="px-3 py-1.5 text-xs font-bold text-primary-foreground bg-primary hover:bg-primary/90 disabled:opacity-50 rounded-md shadow-xs transition-colors cursor-pointer"
            >
              {submittingCorrection ? "Submitting..." : "Save Correction"}
            </button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Single Message Confirmation Dialog */}
      <Dialog
        open={deleteMessageTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deletingMessage) setDeleteMessageTarget(null);
        }}
      >
        <DialogContent className="max-w-sm bg-card text-card-foreground border-border">
          <DialogHeader>
            <DialogTitle className="text-sm font-bold flex items-center gap-1.5 text-foreground">
              <Trash2 className="h-4 w-4 text-red-500" /> Delete Message
            </DialogTitle>
            <DialogDescription className="text-xs text-muted-foreground">
              Permanently remove this message from the thread and cancel any pending outbound job linked to it?
            </DialogDescription>
          </DialogHeader>
          <DialogFooter className="gap-1">
            <button
              type="button"
              onClick={() => setDeleteMessageTarget(null)}
              disabled={deletingMessage}
              className="px-3 py-1.5 text-xs font-semibold text-muted-foreground hover:text-foreground bg-card dark:bg-muted/20 border border-border rounded-md hover:bg-muted transition-colors cursor-pointer"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={deletingMessage}
              onClick={() => void handleConfirmDeleteMessage()}
              className="px-3 py-1.5 text-xs font-bold text-white bg-red-600 hover:bg-red-700 disabled:opacity-50 rounded-md shadow-xs transition-colors cursor-pointer"
            >
              {deletingMessage ? "Deleting..." : "Delete"}
            </button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Thread Confirmation Dialog */}
      <Dialog
        open={confirmDeleteOpen}
        onOpenChange={(open) => {
          if (!open && !deletingThread) setConfirmDeleteOpen(false);
        }}
      >
        <DialogContent className="max-w-sm bg-card text-card-foreground border-border">
          <DialogHeader>
            <DialogTitle className="text-sm font-bold flex items-center gap-1.5 text-foreground">
              <Trash2 className="h-4 w-4 text-red-500" /> Delete Conversation
            </DialogTitle>
            <DialogDescription className="text-xs text-muted-foreground">
              Remove this conversation from the inbox and cancel any pending AI replies? If the customer texts again
              later, the thread will automatically reopen.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter className="gap-1">
            <button
              type="button"
              onClick={() => setConfirmDeleteOpen(false)}
              disabled={deletingThread}
              className="px-3 py-1.5 text-xs font-semibold text-muted-foreground hover:text-foreground bg-card dark:bg-muted/20 border border-border rounded-md hover:bg-muted transition-colors cursor-pointer"
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={deletingThread}
              onClick={handleConfirmDeleteThread}
              className="px-3 py-1.5 text-xs font-bold text-white bg-red-600 hover:bg-red-700 disabled:opacity-50 rounded-md shadow-xs transition-colors cursor-pointer"
            >
              {deletingThread ? "Deleting..." : "Delete"}
            </button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
