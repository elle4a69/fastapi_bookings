import React, { useState, useEffect, useCallback } from 'react';
import { Card, CardContent } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Database,
  RefreshCw,
  Sparkles,
  Layers,
  Activity,
  ListFilter,
  CheckCircle,
  XCircle,
  AlertTriangle,
  ShieldCheck,
  FileText,
  Wand2,
  Pencil,
  Check,
  X,
  MessageSquare,
  Upload,
  Trash2,
  Search,
  Cpu,
} from 'lucide-react';
import { toast } from 'sonner';
import { apiClient } from '@/lib/api';
import type {
  ProviderItem,
  CuratedMemoryItem,
  EpistemicGraphData,
  PipelineStatusData,
  DrawerDetailContext,
  KnowledgeProposalItem,
  GraphNode,
  EmbeddingsStatusData,
  SmsPairCandidate,
  SmsPairPreviewResponse,
  KnowledgeAuditIssueItem,
  IntegrityRunResponse,
  KnowledgeFileItem,
} from '../types';
import { LearningPipelineFlow } from '../components/learning-pipeline-flow';
import { EpistemicGraphCanvas } from '../components/epistemic-graph-canvas';
import { KnowledgeLedgerTable } from '../components/knowledge-ledger-table';
import { ProvenanceLifecycleDrawer } from '../components/provenance-lifecycle-drawer';

interface KnowledgeCuratorTabProps {
  selectedProvider: ProviderItem | null;
}

type SubViewKey = 'pipeline-graph' | 'ledger' | 'proposals' | 'integrity' | 'files';

export const KnowledgeCuratorTab: React.FC<KnowledgeCuratorTabProps> = ({ selectedProvider }) => {
  // Navigation / View Switcher
  const [activeView, setActiveView] = useState<SubViewKey>('pipeline-graph');
  const [selectedStageId, setSelectedStageId] = useState<number | null>(null);

  // Drawer state
  const [isDrawerOpen, setIsDrawerOpen] = useState(false);
  const [drawerContext, setDrawerContext] = useState<DrawerDetailContext | null>(null);

  // Live Backend Data States
  const [pipelineData, setPipelineData] = useState<PipelineStatusData | null>(null);
  const [graphData, setGraphData] = useState<EpistemicGraphData | null>(null);
  const [memories, setMemories] = useState<CuratedMemoryItem[]>([]);
  const [proposals, setProposals] = useState<KnowledgeProposalItem[]>([]);
  const [proposalFilter, setProposalFilter] = useState<string>('all');
  const [embeddingsStatus, setEmbeddingsStatus] = useState<EmbeddingsStatusData | null>(null);
  const [auditIssues, setAuditIssues] = useState<KnowledgeAuditIssueItem[]>([]);
  const [auditStatusFilter, setAuditStatusFilter] = useState<string>('open');
  const [knowledgeFiles, setKnowledgeFiles] = useState<KnowledgeFileItem[]>([]);

  // Loading States
  const [isLoadingPipeline, setIsLoadingPipeline] = useState(false);
  const [isLoadingGraph, setIsLoadingGraph] = useState(false);
  const [isLoadingMemories, setIsLoadingMemories] = useState(false);
  const [isLoadingProposals, setIsLoadingProposals] = useState(false);
  const [isBackfilling, setIsBackfilling] = useState(false);
  const [curatingProposalId, setCuratingProposalId] = useState<number | null>(null);

  // Proposal Power Tools State
  const [selectedProposalIds, setSelectedProposalIds] = useState<number[]>([]);
  const [editingProposalId, setEditingProposalId] = useState<number | null>(null);
  const [editQueryDraft, setEditQueryDraft] = useState('');
  const [editResponseDraft, setEditResponseDraft] = useState('');
  const [isBulkOperating, setIsBulkOperating] = useState(false);

  // SMS Pair Mining Modal State
  const [isSmsMinerOpen, setIsSmsMinerOpen] = useState(false);
  const [smsLookbackDays, setSmsLookbackDays] = useState(90);
  const [smsMaxPairs, setSmsMaxPairs] = useState(40);
  const [isMiningPreview, setIsMiningPreview] = useState(false);
  const [isImportingPairs, setIsImportingPairs] = useState(false);
  const [minedCandidates, setMinedCandidates] = useState<SmsPairCandidate[]>([]);
  const [selectedCandidateIndexes, setSelectedCandidateIndexes] = useState<number[]>([]);

  // Integrity Audit State
  const [isRunningAudit, setIsRunningAudit] = useState(false);
  const [generateOwnerQuestions, setGenerateOwnerQuestions] = useState(false);
  const [resolvingIssueId, setResolvingIssueId] = useState<number | null>(null);

  // Knowledge Files State
  const [selectedFile, setSelectedFile] = useState<KnowledgeFileItem | null>(null);
  const [fileContentDraft, setFileContentDraft] = useState('');
  const [newFilename, setNewFilename] = useState('');
  const [newFileContent, setNewFileContent] = useState('');
  const [isCreatingFile, setIsCreatingFile] = useState(false);
  const [isSavingFile, setIsSavingFile] = useState(false);
  const [fileSearchQuery, setFileSearchQuery] = useState('');
  const [fileSearchMatches, setFileSearchMatches] = useState<Array<{ line_number: number; line: string }>>([]);
  const [filePurgeQuery, setFilePurgeQuery] = useState('');

  // 1. Fetch Pipeline Status
  const fetchPipelineStatus = useCallback(() => {
    setIsLoadingPipeline(true);
    const qs = selectedProvider?.id ? `?provider_id=${selectedProvider.id}` : '';
    apiClient
      .get<PipelineStatusData>(`/api/admin/assistant-studio/curator/pipeline-status${qs}`)
      .then((data) => {
        if (data && data.ok) setPipelineData(data);
      })
      .catch((err) => console.error('Failed to load pipeline status:', err))
      .finally(() => setIsLoadingPipeline(false));
  }, [selectedProvider?.id]);

  // 2. Fetch Epistemic Graph
  const fetchGraphData = useCallback(() => {
    setIsLoadingGraph(true);
    const qs = selectedProvider?.id ? `?provider_id=${selectedProvider.id}` : '';
    apiClient
      .get<EpistemicGraphData>(`/api/admin/assistant-studio/curator/graph-nodes${qs}`)
      .then((data) => {
        if (data && data.ok) setGraphData(data);
      })
      .catch((err) => console.error('Failed to load graph nodes:', err))
      .finally(() => setIsLoadingGraph(false));
  }, [selectedProvider?.id]);

  // 3. Fetch Curated Memories Ledger
  const fetchMemories = useCallback(() => {
    setIsLoadingMemories(true);
    const qs = selectedProvider?.id ? `?provider_id=${selectedProvider.id}` : '';
    apiClient
      .get<CuratedMemoryItem[]>(`/api/admin/assistant-studio/curator/memories${qs}`)
      .then((data) => {
        if (Array.isArray(data)) setMemories(data);
      })
      .catch((err) => console.error('Failed to load memories:', err))
      .finally(() => setIsLoadingMemories(false));
  }, [selectedProvider?.id]);

  // 4. Fetch Knowledge Proposals
  const fetchProposals = useCallback(() => {
    setIsLoadingProposals(true);
    const pParam = selectedProvider?.id ? `provider_id=${selectedProvider.id}` : '';
    const sParam = proposalFilter !== 'all' ? `status=${proposalFilter}` : '';
    const qs = [pParam, sParam].filter(Boolean).join('&');
    const url = `/api/admin/assistant-studio/curator/proposals${qs ? `?${qs}` : ''}`;

    apiClient
      .get<KnowledgeProposalItem[]>(url)
      .then((data) => {
        if (Array.isArray(data)) {
          setProposals(data);
          setSelectedProposalIds((prev) =>
            prev.filter((id) => data.some((p) => p.id === id && p.status === 'pending'))
          );
        }
      })
      .catch((err) => console.error('Failed to load proposals:', err))
      .finally(() => setIsLoadingProposals(false));
  }, [selectedProvider?.id, proposalFilter]);

  // 5. Fetch Embeddings Status
  const fetchEmbeddingsStatus = useCallback(() => {
    const qs = selectedProvider?.id ? `?provider_id=${selectedProvider.id}` : '';
    apiClient
      .get<EmbeddingsStatusData>(`/api/admin/assistant-studio/curator/embeddings/status${qs}`)
      .then((data) => {
        if (data && data.ok) setEmbeddingsStatus(data);
      })
      .catch((err) => console.error('Failed to load embeddings status:', err));
  }, [selectedProvider?.id]);

  // 6. Fetch Integrity Audit Issues
  const fetchAuditIssues = useCallback(() => {
    const pParam = selectedProvider?.id ? `provider_id=${selectedProvider.id}` : '';
    const sParam = auditStatusFilter !== 'all' ? `status=${auditStatusFilter}` : 'status=all';
    const qs = [pParam, sParam].filter(Boolean).join('&');
    apiClient
      .get<KnowledgeAuditIssueItem[]>(`/api/admin/assistant-studio/curator/integrity/issues?${qs}`)
      .then((data) => {
        if (Array.isArray(data)) setAuditIssues(data);
      })
      .catch((err) => console.error('Failed to load integrity issues:', err));
  }, [selectedProvider?.id, auditStatusFilter]);

  // 7. Fetch Knowledge Files
  const fetchKnowledgeFiles = useCallback(() => {
    const qs = selectedProvider?.id ? `?provider_id=${selectedProvider.id}` : '';
    apiClient
      .get<KnowledgeFileItem[]>(`/api/admin/assistant-studio/curator/knowledge-files${qs}`)
      .then((data) => {
        if (Array.isArray(data)) setKnowledgeFiles(data);
      })
      .catch((err) => console.error('Failed to load knowledge files:', err));
  }, [selectedProvider?.id]);

  // Refresh All Data
  const refreshAll = useCallback(() => {
    fetchPipelineStatus();
    fetchGraphData();
    fetchMemories();
    fetchProposals();
    fetchEmbeddingsStatus();
    fetchAuditIssues();
    fetchKnowledgeFiles();
  }, [
    fetchPipelineStatus,
    fetchGraphData,
    fetchMemories,
    fetchProposals,
    fetchEmbeddingsStatus,
    fetchAuditIssues,
    fetchKnowledgeFiles,
  ]);

  useEffect(() => {
    refreshAll();
  }, [refreshAll]);

  // Backfill Embeddings
  const handleBackfillEmbeddings = async () => {
    setIsBackfilling(true);
    try {
      const res = await apiClient.post<{
        ok: boolean;
        processed: number;
        remaining_unembedded: number;
        model: string;
      }>('/api/admin/assistant-studio/curator/embeddings/backfill', {
        provider_id: selectedProvider?.id ?? null,
        limit: 100,
      });
      toast.success(
        `Backfilled ${res.processed} embeddings with ${res.model} (${res.remaining_unembedded} remaining).`
      );
      fetchEmbeddingsStatus();
      fetchPipelineStatus();
    } catch (err: any) {
      toast.error(err?.message || 'Embedding backfill failed');
    } finally {
      setIsBackfilling(false);
    }
  };

  // Drawer helpers
  const handleSelectNode = (node: GraphNode) => {
    const matchedMemory = node.curated_memory_id
      ? memories.find((m) => m.id === node.curated_memory_id)
      : null;
    setDrawerContext({ itemType: 'node', node, memory: matchedMemory });
    setIsDrawerOpen(true);
  };

  const handleSelectMemoryForDrawer = (memory: CuratedMemoryItem) => {
    setDrawerContext({ itemType: 'memory', memory });
    setIsDrawerOpen(true);
  };

  // Proposal Curation
  const handleCurateProposal = async (
    id: number,
    action: 'approved' | 'quarantined' | 'rejected',
    isStyle: boolean,
    edited?: { user_query: string; response: string }
  ) => {
    setCuratingProposalId(id);
    try {
      await apiClient.post(`/api/admin/assistant-studio/curator/proposals/${id}/curate`, {
        action,
        ...(edited
          ? { edited_user_query: edited.user_query, edited_response: edited.response }
          : {}),
      });
      if (action === 'approved') {
        toast.success(
          isStyle
            ? `Proposal #${id} approved into MessageStyleExample (Tier 8 Guidance).`
            : `Proposal #${id} approved into CuratedMemory (Tier 7 Durable Fact).`
        );
      } else if (action === 'quarantined') {
        toast.warning(`Proposal #${id} moved to quarantine.`);
      } else {
        toast.info(`Proposal #${id} marked as rejected.`);
      }
      setEditingProposalId(null);
      refreshAll();
    } catch (err: any) {
      toast.error(err?.message || 'Failed to curate proposal');
    } finally {
      setCuratingProposalId(null);
    }
  };

  // Save inline edit on proposal
  const handleSaveProposalEdit = async (id: number) => {
    setCuratingProposalId(id);
    try {
      await apiClient.patch(`/api/admin/assistant-studio/curator/proposals/${id}`, {
        user_query: editQueryDraft,
        proposed_response: editResponseDraft,
      });
      toast.success(`Proposal #${id} updated.`);
      setEditingProposalId(null);
      fetchProposals();
    } catch (err: any) {
      toast.error(err?.message || 'Failed to update proposal');
    } finally {
      setCuratingProposalId(null);
    }
  };

  // AI Redraft single proposal
  const handleRedraftProposal = async (id: number) => {
    setCuratingProposalId(id);
    try {
      await apiClient.post(`/api/admin/assistant-studio/curator/proposals/${id}/redraft`, {});
      toast.success(`Proposal #${id} redrafted cleanly.`);
      fetchProposals();
    } catch (err: any) {
      toast.error(err?.message || 'AI redraft failed');
    } finally {
      setCuratingProposalId(null);
    }
  };

  // Bulk Proposal Operations
  const handleRedraftPending = async () => {
    setIsBulkOperating(true);
    try {
      const res = await apiClient.post<{ ok: boolean; redrafted_count: number }>(
        '/api/admin/assistant-studio/curator/proposals/redraft-pending',
        { provider_id: selectedProvider?.id ?? null, limit: 20 }
      );
      toast.success(`AI-redrafted ${res.redrafted_count} pending proposals.`);
      fetchProposals();
    } catch (err: any) {
      toast.error(err?.message || 'Bulk redraft failed');
    } finally {
      setIsBulkOperating(false);
    }
  };

  const handleApproveSelected = async () => {
    if (selectedProposalIds.length === 0) return;
    setIsBulkOperating(true);
    try {
      const res = await apiClient.post<{
        ok: boolean;
        approved_count: number;
        rejected_unsafe_count: number;
      }>('/api/admin/assistant-studio/curator/proposals/approve-selected', {
        proposal_ids: selectedProposalIds,
      });
      toast.success(
        `Approved ${res.approved_count} selected proposals (${res.rejected_unsafe_count} rejected by safety gate).`
      );
      setSelectedProposalIds([]);
      refreshAll();
    } catch (err: any) {
      toast.error(err?.message || 'Approve selected failed');
    } finally {
      setIsBulkOperating(false);
    }
  };

  const handleApproveAllPending = async () => {
    setIsBulkOperating(true);
    try {
      const res = await apiClient.post<{
        ok: boolean;
        approved_count: number;
        rejected_unsafe_count: number;
      }>('/api/admin/assistant-studio/curator/proposals/approve-pending', {
        provider_id: selectedProvider?.id ?? null,
        limit: 50,
      });
      toast.success(
        `Approved ${res.approved_count} pending proposals (${res.rejected_unsafe_count} rejected by safety gate).`
      );
      setSelectedProposalIds([]);
      refreshAll();
    } catch (err: any) {
      toast.error(err?.message || 'Approve all pending failed');
    } finally {
      setIsBulkOperating(false);
    }
  };

  // SMS Pair Mining Handlers
  const handlePreviewSmsPairs = async () => {
    setIsMiningPreview(true);
    try {
      const res = await apiClient.post<SmsPairPreviewResponse>(
        '/api/admin/assistant-studio/curator/learnings/sms-pair-preview',
        {
          provider_id: selectedProvider?.id ?? null,
          lookback_days: smsLookbackDays,
          max_pairs: smsMaxPairs,
        }
      );
      setMinedCandidates(res.candidates || []);
      setSelectedCandidateIndexes((res.candidates || []).map((_, idx) => idx));
      toast.info(
        `Scanned ${res.scanned_pairs} SMS pairs: ${res.candidates.length} safe candidates found (${res.filtered_out} filtered).`
      );
    } catch (err: any) {
      toast.error(err?.message || 'SMS pair preview failed');
    } finally {
      setIsMiningPreview(false);
    }
  };

  const handleImportSmsPairs = async () => {
    const chosen = selectedCandidateIndexes
      .map((idx) => minedCandidates[idx])
      .filter(Boolean);
    if (chosen.length === 0) return;
    setIsImportingPairs(true);
    try {
      const res = await apiClient.post<{
        ok: boolean;
        imported_count: number;
        skipped_duplicates: number;
      }>('/api/admin/assistant-studio/curator/learnings/sms-pair-import', {
        provider_id: selectedProvider?.id ?? null,
        candidates: chosen,
      });
      toast.success(
        `Imported ${res.imported_count} proposals (${res.skipped_duplicates} duplicates skipped).`
      );
      setIsSmsMinerOpen(false);
      setMinedCandidates([]);
      setSelectedCandidateIndexes([]);
      fetchProposals();
    } catch (err: any) {
      toast.error(err?.message || 'SMS pair import failed');
    } finally {
      setIsImportingPairs(false);
    }
  };

  // Integrity Audit Handlers
  const handleRunIntegrityAudit = async () => {
    setIsRunningAudit(true);
    try {
      const res = await apiClient.post<IntegrityRunResponse>(
        '/api/admin/assistant-studio/curator/integrity/run',
        {
          provider_id: selectedProvider?.id ?? null,
          stale_days: 180,
          generate_owner_questions: generateOwnerQuestions,
        }
      );
      setAuditIssues(res.issues || []);
      toast.success(
        `Audit complete (${res.scanned_memories} active memories scanned, ${res.issues_found} issues found).`
      );
      if (res.owner_questions_status === 'error' || res.owner_questions_status === 'unavailable_no_api_key') {
        toast.warning(`Owner questions: ${res.owner_questions_error || res.owner_questions_status}`);
      }
    } catch (err: any) {
      toast.error(err?.message || 'Integrity audit failed');
    } finally {
      setIsRunningAudit(false);
    }
  };

  const handleResolveIssue = async (issueId: number, action: string) => {
    setResolvingIssueId(issueId);
    try {
      await apiClient.post(`/api/admin/assistant-studio/curator/integrity/issues/${issueId}/resolve`, {
        action,
      });
      toast.success(`Issue #${issueId} resolved (${action}).`);
      refreshAll();
    } catch (err: any) {
      toast.error(err?.message || 'Failed to resolve audit issue');
    } finally {
      setResolvingIssueId(null);
    }
  };

  // Knowledge Files Handlers
  const handleOpenFile = async (fileId: number) => {
    try {
      const full = await apiClient.get<KnowledgeFileItem>(
        `/api/admin/assistant-studio/curator/knowledge-files/${fileId}`
      );
      setSelectedFile(full);
      setFileContentDraft(full.content || '');
      setFileSearchMatches([]);
    } catch (err: any) {
      toast.error(err?.message || 'Failed to load file');
    }
  };

  const handleCreateFile = async () => {
    if (!newFilename.trim()) {
      toast.error('Enter a filename (e.g. clinic_faq.md)');
      return;
    }
    setIsCreatingFile(true);
    try {
      const created = await apiClient.post<KnowledgeFileItem>(
        '/api/admin/assistant-studio/curator/knowledge-files',
        {
          filename: newFilename.trim(),
          content: newFileContent,
          provider_id: selectedProvider?.id ?? null,
        }
      );
      toast.success(`Created ${created.filename}.`);
      setNewFilename('');
      setNewFileContent('');
      fetchKnowledgeFiles();
      setSelectedFile(created);
      setFileContentDraft(created.content || '');
    } catch (err: any) {
      toast.error(err?.message || 'Failed to create file');
    } finally {
      setIsCreatingFile(false);
    }
  };

  const handleUploadLocalFile = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    if (file.size > 2 * 1024 * 1024) {
      toast.error('File exceeds the 2 MiB maximum limit.');
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setNewFilename(file.name);
      setNewFileContent(String(reader.result || ''));
    };
    reader.readAsText(file);
  };

  const handleSaveFile = async () => {
    if (!selectedFile) return;
    setIsSavingFile(true);
    try {
      const updated = await apiClient.put<KnowledgeFileItem>(
        `/api/admin/assistant-studio/curator/knowledge-files/${selectedFile.id}`,
        { content: fileContentDraft }
      );
      setSelectedFile(updated);
      setFileContentDraft(updated.content || '');
      toast.success(`Saved ${updated.filename} (${updated.size_bytes} bytes).`);
      fetchKnowledgeFiles();
    } catch (err: any) {
      toast.error(err?.message || 'Failed to save file');
    } finally {
      setIsSavingFile(false);
    }
  };

  const handleDeleteFile = async (fileId: number) => {
    try {
      await apiClient.delete(`/api/admin/assistant-studio/curator/knowledge-files/${fileId}`);
      toast.info('Knowledge file deleted.');
      if (selectedFile?.id === fileId) {
        setSelectedFile(null);
        setFileContentDraft('');
      }
      fetchKnowledgeFiles();
    } catch (err: any) {
      toast.error(err?.message || 'Failed to delete file');
    }
  };

  const handleSearchFile = async () => {
    if (!selectedFile || !fileSearchQuery.trim()) return;
    try {
      const res = await apiClient.post<{
        ok: boolean;
        match_count: number;
        matches: Array<{ line_number: number; line: string }>;
      }>(`/api/admin/assistant-studio/curator/knowledge-files/${selectedFile.id}/search`, {
        query: fileSearchQuery.trim(),
      });
      setFileSearchMatches(res.matches || []);
      toast.info(`Found ${res.match_count} matching line(s).`);
    } catch (err: any) {
      toast.error(err?.message || 'File search failed');
    }
  };

  const handlePurgeFileLines = async () => {
    if (!selectedFile || !filePurgeQuery.trim()) return;
    try {
      const res = await apiClient.post<{ ok: boolean; removed_lines: number }>(
        `/api/admin/assistant-studio/curator/knowledge-files/${selectedFile.id}/purge`,
        { query: filePurgeQuery.trim() }
      );
      toast.success(`Purged ${res.removed_lines} matching line(s).`);
      setFilePurgeQuery('');
      handleOpenFile(selectedFile.id);
      fetchKnowledgeFiles();
    } catch (err: any) {
      toast.error(err?.message || 'Line purge failed');
    }
  };

  const pendingProposals = proposals.filter((p) => p.status === 'pending');

  return (
    <div className="space-y-6">
      {/* Top Header & View Navigator */}
      <div className="flex flex-col gap-4 pb-3 border-b">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-xl font-bold tracking-tight flex items-center gap-2">
                <Database className="h-5 w-5 text-primary" />
                Autonomous Knowledge Curator
              </h2>
              <Badge variant="outline" className="font-mono text-xs">
                Master Spec 54
              </Badge>
              {embeddingsStatus && (
                <Badge
                  variant="outline"
                  className={`font-mono text-xs gap-1 ${
                    embeddingsStatus.configured
                      ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border-emerald-500/30'
                      : 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border-amber-500/30'
                  }`}
                >
                  <Cpu className="h-3 w-3" />
                  Embeddings: {embeddingsStatus.embedded_count}/{embeddingsStatus.total_active} (
                  {embeddingsStatus.coverage_pct}%)
                </Badge>
              )}
            </div>
            <p className="text-sm text-muted-foreground mt-0.5">
              Multi-tenant knowledge lifecycle: OpenAI 1536-dim pgvector index, SMS pair mining, 11-check integrity audit, and scoped knowledge files.
            </p>
          </div>

          <div className="flex items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              onClick={handleBackfillEmbeddings}
              disabled={isBackfilling || !embeddingsStatus?.configured}
              className="h-8 text-xs gap-1.5"
              title={
                embeddingsStatus?.configured
                  ? `Backfill missing vectors via ${embeddingsStatus.model}`
                  : 'Configure OPENAI_API_KEY to enable semantic embeddings'
              }
            >
              <Cpu className={`h-3.5 w-3.5 ${isBackfilling ? 'animate-spin' : ''}`} />
              {isBackfilling
                ? 'Backfilling...'
                : `Backfill Embeddings${
                    embeddingsStatus && embeddingsStatus.unembedded_count > 0
                      ? ` (${embeddingsStatus.unembedded_count})`
                      : ''
                  }`}
            </Button>
          </div>
        </div>

        {/* View Switcher Controls */}
        <div className="flex flex-wrap items-center gap-1.5 p-1 rounded-lg border bg-muted/30 self-start">
          <button
            onClick={() => setActiveView('pipeline-graph')}
            className={`px-3 py-1.5 rounded-md text-xs font-medium flex items-center gap-1.5 transition-colors ${
              activeView === 'pipeline-graph'
                ? 'bg-primary text-primary-foreground shadow-xs'
                : 'text-muted-foreground hover:bg-muted'
            }`}
          >
            <Activity className="h-3.5 w-3.5" />
            Pipeline & Graph
          </button>

          <button
            onClick={() => setActiveView('ledger')}
            className={`px-3 py-1.5 rounded-md text-xs font-medium flex items-center gap-1.5 transition-colors ${
              activeView === 'ledger'
                ? 'bg-primary text-primary-foreground shadow-xs'
                : 'text-muted-foreground hover:bg-muted'
            }`}
          >
            <Layers className="h-3.5 w-3.5" />
            Knowledge Ledger ({memories.length})
          </button>

          <button
            onClick={() => setActiveView('proposals')}
            className={`px-3 py-1.5 rounded-md text-xs font-medium flex items-center gap-1.5 transition-colors ${
              activeView === 'proposals'
                ? 'bg-primary text-primary-foreground shadow-xs'
                : 'text-muted-foreground hover:bg-muted'
            }`}
          >
            <ListFilter className="h-3.5 w-3.5" />
            Proposals Queue ({pendingProposals.length})
          </button>

          <button
            onClick={() => setActiveView('integrity')}
            className={`px-3 py-1.5 rounded-md text-xs font-medium flex items-center gap-1.5 transition-colors ${
              activeView === 'integrity'
                ? 'bg-primary text-primary-foreground shadow-xs'
                : 'text-muted-foreground hover:bg-muted'
            }`}
          >
            <ShieldCheck className="h-3.5 w-3.5" />
            Integrity Audit ({auditIssues.filter((i) => i.status === 'open').length})
          </button>

          <button
            onClick={() => setActiveView('files')}
            className={`px-3 py-1.5 rounded-md text-xs font-medium flex items-center gap-1.5 transition-colors ${
              activeView === 'files'
                ? 'bg-primary text-primary-foreground shadow-xs'
                : 'text-muted-foreground hover:bg-muted'
            }`}
          >
            <FileText className="h-3.5 w-3.5" />
            Knowledge Files ({knowledgeFiles.length})
          </button>
        </div>
      </div>

      {/* Safety Invariant Notice */}
      <div className="p-3 rounded-lg border border-amber-500/30 bg-amber-500/[0.03] flex items-start gap-3 text-xs">
        <AlertTriangle className="h-4 w-4 text-amber-500 shrink-0 mt-0.5" />
        <div className="space-y-0.5">
          <span className="font-semibold text-foreground">Anti-Hallucination & Scope Invariant:</span>
          <p className="text-muted-foreground leading-relaxed">
            Dynamic operational facts (prices, real-time availability slots, client phone numbers, booking IDs) are strictly forbidden in CuratedMemory.
            Layer 2 Operational Tool Truth overrides Layer 6 Curated Factual Context.
          </p>
        </div>
      </div>

      {/* Sub-View 1: Pipeline Flow & Epistemic Graph */}
      {activeView === 'pipeline-graph' && (
        <div className="space-y-6">
          <LearningPipelineFlow
            pipelineData={pipelineData}
            isLoading={isLoadingPipeline}
            selectedStageId={selectedStageId}
            onSelectStage={(stageId) => setSelectedStageId(stageId)}
            onRefresh={refreshAll}
          />
          <EpistemicGraphCanvas
            graphData={graphData}
            isLoading={isLoadingGraph}
            selectedProvider={selectedProvider}
            onSelectNode={handleSelectNode}
            onRefresh={refreshAll}
          />
        </div>
      )}

      {/* Sub-View 2: Knowledge Ledger Table */}
      {activeView === 'ledger' && (
        <KnowledgeLedgerTable
          memories={memories}
          isLoading={isLoadingMemories}
          selectedProvider={selectedProvider}
          onRefresh={refreshAll}
          onSelectMemoryForDrawer={handleSelectMemoryForDrawer}
        />
      )}

      {/* Sub-View 3: Proposals Queue + Power Tools */}
      {activeView === 'proposals' && (
        <div className="space-y-4">
          <div className="flex flex-col md:flex-row md:items-center justify-between gap-3 pb-2 border-b">
            <div>
              <h3 className="text-sm font-semibold flex items-center gap-2">
                <Sparkles className="h-4 w-4 text-primary" />
                Human-in-the-Loop Review Queue
              </h3>
              <p className="text-xs text-muted-foreground mt-0.5">
                Edit, AI-redraft, mine historical SMS pairs, or bulk-approve pending knowledge proposals.
              </p>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <Button
                variant="outline"
                size="sm"
                onClick={() => setIsSmsMinerOpen(true)}
                className="h-8 text-xs gap-1.5"
              >
                <MessageSquare className="h-3.5 w-3.5" />
                Mine SMS Pairs
              </Button>
              <Button
                variant="outline"
                size="sm"
                disabled={isBulkOperating || pendingProposals.length === 0}
                onClick={handleRedraftPending}
                className="h-8 text-xs gap-1.5"
              >
                <Wand2 className="h-3.5 w-3.5" />
                AI Redraft Pending
              </Button>
              {selectedProposalIds.length > 0 && (
                <Button
                  size="sm"
                  disabled={isBulkOperating}
                  onClick={handleApproveSelected}
                  className="h-8 text-xs gap-1 bg-emerald-600 hover:bg-emerald-700 text-white"
                >
                  <CheckCircle className="h-3.5 w-3.5" />
                  Approve Selected ({selectedProposalIds.length})
                </Button>
              )}
              <Button
                variant="outline"
                size="sm"
                disabled={isBulkOperating || pendingProposals.length === 0}
                onClick={handleApproveAllPending}
                className="h-8 text-xs gap-1 text-emerald-700 border-emerald-500/40"
              >
                <CheckCircle className="h-3.5 w-3.5" />
                Approve All Pending
              </Button>

              <select
                value={proposalFilter}
                onChange={(e) => setProposalFilter(e.target.value)}
                className="h-8 text-xs rounded-md border border-input bg-background px-2.5 py-1 text-foreground"
              >
                <option value="all">All Proposals</option>
                <option value="pending">Pending Review Only</option>
                <option value="accepted">Accepted / Approved</option>
                <option value="quarantined">Quarantined</option>
                <option value="rejected">Rejected</option>
              </select>

              <Button
                variant="outline"
                size="sm"
                onClick={fetchProposals}
                disabled={isLoadingProposals}
                className="h-8 text-xs gap-1"
              >
                <RefreshCw className={`h-3 w-3 ${isLoadingProposals ? 'animate-spin' : ''}`} />
                Refresh
              </Button>
            </div>
          </div>

          {/* Proposals List */}
          <div className="space-y-3">
            {isLoadingProposals && proposals.length === 0 ? (
              <div className="py-16 text-center text-muted-foreground">
                <RefreshCw className="h-6 w-6 animate-spin mx-auto mb-2 text-primary" />
                <p className="text-xs">Loading curator proposals from database...</p>
              </div>
            ) : proposals.length === 0 ? (
              <div className="py-16 text-center text-muted-foreground border rounded-xl bg-card">
                <Database className="h-8 w-8 mx-auto mb-2 opacity-40" />
                <p className="text-sm font-medium">No proposals matching filter &quot;{proposalFilter}&quot;.</p>
                <p className="text-xs mt-1">
                  Proposals are surfaced autonomously or mined from historical SMS replies.
                </p>
              </div>
            ) : (
              proposals.map((p) => {
                const isPending = p.status === 'pending';
                const isProcessing = curatingProposalId === p.id;
                const isEditing = editingProposalId === p.id;
                const isSelected = selectedProposalIds.includes(p.id);
                const isStyleGuidance =
                  p.knowledge_kind === 'style_example' ||
                  p.category === 'style' ||
                  p.proposal_type === 'style';

                return (
                  <Card key={p.id} className="border transition-all bg-card">
                    <CardContent className="p-4 space-y-3">
                      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2">
                          {isPending && (
                            <input
                              type="checkbox"
                              checked={isSelected}
                              onChange={(e) => {
                                if (e.target.checked) {
                                  setSelectedProposalIds((prev) => [...prev, p.id]);
                                } else {
                                  setSelectedProposalIds((prev) => prev.filter((id) => id !== p.id));
                                }
                              }}
                              className="h-4 w-4 rounded border-input"
                              aria-label={`Select proposal ${p.id}`}
                            />
                          )}
                          <Badge variant="outline" className="font-mono text-[11px] font-semibold">
                            Proposal #{p.id}
                          </Badge>
                          <Badge
                            variant="outline"
                            className={`text-[10px] uppercase font-bold font-mono ${
                              p.status === 'accepted' || p.status === 'approved'
                                ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-400 border-emerald-500/30'
                                : p.status === 'quarantined'
                                ? 'bg-amber-500/15 text-amber-700 dark:text-amber-400 border-amber-500/30'
                                : p.status === 'rejected'
                                ? 'bg-rose-500/15 text-rose-700 dark:text-rose-400 border-rose-500/30'
                                : 'bg-blue-500/15 text-blue-700 dark:text-blue-400 border-blue-500/30'
                            }`}
                          >
                            {p.status}
                          </Badge>
                          {isStyleGuidance ? (
                            <Badge variant="outline" className="bg-purple-500/10 text-purple-600 border-purple-500/30 text-[10px] gap-1 font-medium">
                              <Sparkles className="h-3 w-3" />
                              Style Guidance → MessageStyleExample
                            </Badge>
                          ) : (
                            <Badge variant="outline" className="bg-cyan-500/10 text-cyan-600 border-cyan-500/30 text-[10px] gap-1 font-medium">
                              <Layers className="h-3 w-3" />
                              Factual Proposal → CuratedMemory
                            </Badge>
                          )}
                          <Badge variant="secondary" className="text-[10px] font-mono">
                            Category: {p.category}
                          </Badge>
                        </div>
                        <span className="text-[11px] text-muted-foreground font-mono">
                          Confidence: {Math.round(p.confidence_score * 100)}%
                        </span>
                      </div>

                      {isEditing ? (
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
                          <div className="space-y-1">
                            <label className="font-semibold text-primary font-mono text-[10px]">
                              Edit Trigger / Query:
                            </label>
                            <textarea
                              value={editQueryDraft}
                              onChange={(e) => setEditQueryDraft(e.target.value)}
                              rows={3}
                              className="w-full rounded-md border border-input bg-background p-2 text-xs"
                            />
                          </div>
                          <div className="space-y-1">
                            <label className="font-semibold text-primary font-mono text-[10px]">
                              Edit Proposed Durable Fact / Response:
                            </label>
                            <textarea
                              value={editResponseDraft}
                              onChange={(e) => setEditResponseDraft(e.target.value)}
                              rows={3}
                              className="w-full rounded-md border border-input bg-background p-2 text-xs"
                            />
                          </div>
                        </div>
                      ) : (
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
                          <div className="p-2.5 rounded-lg bg-muted/30 border space-y-1">
                            <span className="font-semibold text-primary font-mono text-[10px]">
                              Trigger / Context Query:
                            </span>
                            <p className="text-foreground whitespace-pre-wrap">{p.user_query || '(None)'}</p>
                          </div>
                          <div className="p-2.5 rounded-lg bg-primary/[0.03] border border-primary/20 space-y-1">
                            <span className="font-semibold text-primary font-mono text-[10px]">
                              Proposed Durable Fact / Response:
                            </span>
                            <p className="text-foreground font-medium whitespace-pre-wrap">
                              {p.ideal_response || p.proposed_fact || '(None)'}
                            </p>
                          </div>
                        </div>
                      )}

                      {isPending && (
                        <div className="flex flex-wrap items-center justify-end gap-2 pt-2 border-t">
                          {isEditing ? (
                            <>
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={isProcessing}
                                onClick={() => setEditingProposalId(null)}
                                className="h-7 text-xs gap-1"
                              >
                                <X className="h-3.5 w-3.5" />
                                Cancel
                              </Button>
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={isProcessing}
                                onClick={() => handleSaveProposalEdit(p.id)}
                                className="h-7 text-xs gap-1"
                              >
                                <Check className="h-3.5 w-3.5" />
                                Save Draft
                              </Button>
                              <Button
                                size="sm"
                                disabled={isProcessing}
                                onClick={() =>
                                  handleCurateProposal(p.id, 'approved', isStyleGuidance, {
                                    user_query: editQueryDraft,
                                    response: editResponseDraft,
                                  })
                                }
                                className="h-7 text-xs gap-1 bg-emerald-600 hover:bg-emerald-700 text-white"
                              >
                                <CheckCircle className="h-3.5 w-3.5" />
                                Save &amp; Approve
                              </Button>
                            </>
                          ) : (
                            <>
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={isProcessing}
                                onClick={() => {
                                  setEditingProposalId(p.id);
                                  setEditQueryDraft(p.user_query || '');
                                  setEditResponseDraft(p.ideal_response || p.proposed_fact || '');
                                }}
                                className="h-7 text-xs gap-1"
                              >
                                <Pencil className="h-3 w-3" />
                                Edit
                              </Button>
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={isProcessing}
                                onClick={() => handleRedraftProposal(p.id)}
                                className="h-7 text-xs gap-1"
                              >
                                <Wand2 className="h-3 w-3" />
                                AI Redraft
                              </Button>
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={isProcessing}
                                onClick={() => handleCurateProposal(p.id, 'rejected', isStyleGuidance)}
                                className="h-7 text-xs text-rose-600 hover:text-rose-700 hover:bg-rose-500/10"
                              >
                                <XCircle className="h-3.5 w-3.5 mr-1" />
                                Reject
                              </Button>
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={isProcessing}
                                onClick={() => handleCurateProposal(p.id, 'quarantined', isStyleGuidance)}
                                className="h-7 text-xs text-amber-600 hover:text-amber-700 hover:bg-amber-500/10"
                              >
                                <AlertTriangle className="h-3.5 w-3.5 mr-1" />
                                Quarantine
                              </Button>
                              <Button
                                size="sm"
                                disabled={isProcessing}
                                onClick={() => handleCurateProposal(p.id, 'approved', isStyleGuidance)}
                                className="h-7 text-xs gap-1 bg-emerald-600 hover:bg-emerald-700 text-white"
                              >
                                <CheckCircle className="h-3.5 w-3.5" />
                                Approve Fact
                              </Button>
                            </>
                          )}
                        </div>
                      )}
                    </CardContent>
                  </Card>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Sub-View 4: 11-Check Integrity Audit */}
      {activeView === 'integrity' && (
        <div className="space-y-4">
          <div className="flex flex-col md:flex-row md:items-center justify-between gap-3 pb-2 border-b">
            <div>
              <h3 className="text-sm font-semibold flex items-center gap-2">
                <ShieldCheck className="h-4 w-4 text-primary" />
                11-Check Knowledge Integrity Audit
              </h3>
              <p className="text-xs text-muted-foreground mt-0.5">
                Detects duplicates, contradictions, numeric policy conflicts, PII/dynamic leaks, missing embeddings, and stale/expired records.
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <label className="flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer">
                <input
                  type="checkbox"
                  checked={generateOwnerQuestions}
                  onChange={(e) => setGenerateOwnerQuestions(e.target.checked)}
                />
                AI Owner Questions
              </label>
              <select
                value={auditStatusFilter}
                onChange={(e) => setAuditStatusFilter(e.target.value)}
                className="h-8 text-xs rounded-md border border-input bg-background px-2.5 py-1 text-foreground"
              >
                <option value="open">Open Issues</option>
                <option value="resolved">Resolved</option>
                <option value="dismissed">Dismissed</option>
                <option value="all">All Issues</option>
              </select>
              <Button
                size="sm"
                onClick={handleRunIntegrityAudit}
                disabled={isRunningAudit}
                className="h-8 text-xs gap-1.5"
              >
                <ShieldCheck className={`h-3.5 w-3.5 ${isRunningAudit ? 'animate-spin' : ''}`} />
                {isRunningAudit ? 'Running Audit...' : 'Run 11-Check Audit'}
              </Button>
            </div>
          </div>

          <div className="space-y-3">
            {auditIssues.length === 0 ? (
              <div className="py-16 text-center text-muted-foreground border rounded-xl bg-card">
                <ShieldCheck className="h-8 w-8 mx-auto mb-2 opacity-40" />
                <p className="text-sm font-medium">No integrity issues for filter &quot;{auditStatusFilter}&quot;.</p>
                <p className="text-xs mt-1">Run the 11-check audit to inspect active CuratedMemory rows.</p>
              </div>
            ) : (
              auditIssues.map((iss) => {
                const isOpen = iss.status === 'open';
                const isResolving = resolvingIssueId === iss.id;
                return (
                  <Card key={iss.id} className="border bg-card">
                    <CardContent className="p-4 space-y-2.5">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2">
                          <Badge
                            variant="outline"
                            className={`text-[10px] uppercase font-mono font-bold ${
                              iss.severity === 'critical'
                                ? 'bg-rose-500/15 text-rose-700 border-rose-500/40'
                                : iss.severity === 'high'
                                ? 'bg-orange-500/15 text-orange-700 border-orange-500/40'
                                : iss.severity === 'medium'
                                ? 'bg-amber-500/15 text-amber-700 border-amber-500/40'
                                : 'bg-blue-500/15 text-blue-700 border-blue-500/40'
                            }`}
                          >
                            {iss.severity}
                          </Badge>
                          <Badge variant="secondary" className="text-[10px] font-mono">
                            {iss.issue_type}
                          </Badge>
                          <span className="text-xs font-semibold">{iss.title}</span>
                        </div>
                        <span className="text-[11px] font-mono text-muted-foreground">
                          Records: {iss.record_ids.map((id) => `#${id}`).join(', ')}
                        </span>
                      </div>

                      <p className="text-xs text-muted-foreground">{iss.description}</p>

                      {iss.owner_question && (
                        <div className="p-2.5 rounded-md bg-primary/[0.04] border border-primary/20 text-xs">
                          <span className="font-semibold text-primary">Owner Clarification: </span>
                          {iss.owner_question}
                        </div>
                      )}

                      {isOpen && (
                        <div className="flex flex-wrap items-center justify-end gap-2 pt-2 border-t">
                          {iss.record_ids.length > 1 && (
                            <Button
                              size="sm"
                              variant="outline"
                              disabled={isResolving}
                              onClick={() => handleResolveIssue(iss.id, 'keep_newest')}
                              className="h-7 text-xs"
                            >
                              Keep Newest / Supersede Older
                            </Button>
                          )}
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={isResolving}
                            onClick={() => handleResolveIssue(iss.id, 'quarantine')}
                            className="h-7 text-xs text-amber-700"
                          >
                            Quarantine
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            disabled={isResolving}
                            onClick={() => handleResolveIssue(iss.id, 'retract')}
                            className="h-7 text-xs text-rose-700"
                          >
                            Retract
                          </Button>
                          {iss.issue_type === 'stale_unverified' && (
                            <Button
                              size="sm"
                              variant="outline"
                              disabled={isResolving}
                              onClick={() => handleResolveIssue(iss.id, 'mark_verified')}
                              className="h-7 text-xs text-emerald-700"
                            >
                              Mark Verified
                            </Button>
                          )}
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={isResolving}
                            onClick={() => handleResolveIssue(iss.id, 'dismiss')}
                            className="h-7 text-xs"
                          >
                            Dismiss
                          </Button>
                        </div>
                      )}
                    </CardContent>
                  </Card>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Sub-View 5: Tenant-Scoped Knowledge Files */}
      {activeView === 'files' && (
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          {/* Left Column: File List & Upload/Create */}
          <div className="space-y-4">
            <Card className="border bg-card">
              <CardContent className="p-4 space-y-3">
                <div className="flex items-center justify-between">
                  <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                    Create / Upload File (Max 2 MiB)
                  </h3>
                  <label className="text-xs text-primary cursor-pointer flex items-center gap-1 hover:underline">
                    <Upload className="h-3.5 w-3.5" />
                    Load Local
                    <input
                      type="file"
                      accept=".md,.txt,.json,.jsonl,.csv"
                      onChange={handleUploadLocalFile}
                      className="hidden"
                    />
                  </label>
                </div>
                <input
                  type="text"
                  placeholder="filename.md (.md, .txt, .json, .jsonl, .csv)"
                  value={newFilename}
                  onChange={(e) => setNewFilename(e.target.value)}
                  className="w-full h-8 rounded-md border border-input bg-background px-2.5 text-xs"
                />
                <textarea
                  placeholder="UTF-8 knowledge content..."
                  value={newFileContent}
                  onChange={(e) => setNewFileContent(e.target.value)}
                  rows={4}
                  className="w-full rounded-md border border-input bg-background p-2 text-xs font-mono"
                />
                <Button
                  size="sm"
                  onClick={handleCreateFile}
                  disabled={isCreatingFile}
                  className="w-full h-8 text-xs"
                >
                  {isCreatingFile ? 'Creating...' : 'Save New Knowledge File'}
                </Button>
              </CardContent>
            </Card>

            <Card className="border bg-card">
              <CardContent className="p-3 space-y-2">
                <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground px-1">
                  Scoped Files ({knowledgeFiles.length})
                </h3>
                {knowledgeFiles.length === 0 ? (
                  <p className="text-xs text-muted-foreground px-1 py-4 text-center">
                    No knowledge files created yet.
                  </p>
                ) : (
                  <div className="space-y-1">
                    {knowledgeFiles.map((f) => (
                      <div
                        key={f.id}
                        className={`flex items-center justify-between p-2 rounded-md border text-xs cursor-pointer transition-colors ${
                          selectedFile?.id === f.id
                            ? 'bg-primary/10 border-primary/40'
                            : 'hover:bg-muted/50'
                        }`}
                        onClick={() => handleOpenFile(f.id)}
                      >
                        <div className="min-w-0">
                          <p className="font-mono font-medium truncate">{f.filename}</p>
                          <p className="text-[10px] text-muted-foreground">
                            {(f.size_bytes / 1024).toFixed(1)} KB
                          </p>
                        </div>
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleDeleteFile(f.id);
                          }}
                          className="h-6 w-6 p-0 text-rose-600"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </Button>
                      </div>
                    ))}
                  </div>
                )}
              </CardContent>
            </Card>
          </div>

          {/* Right Column: File Editor, Search & Purge */}
          <div className="lg:col-span-2">
            {selectedFile ? (
              <Card className="border bg-card">
                <CardContent className="p-4 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b">
                    <div>
                      <h3 className="text-sm font-mono font-semibold">{selectedFile.filename}</h3>
                      <p className="text-[11px] text-muted-foreground">
                        {selectedFile.content_type} • {selectedFile.size_bytes} bytes • SHA256:{' '}
                        {selectedFile.content_hash.slice(0, 12)}
                      </p>
                    </div>
                    <Button size="sm" onClick={handleSaveFile} disabled={isSavingFile} className="h-8 text-xs">
                      {isSavingFile ? 'Saving...' : 'Save Changes'}
                    </Button>
                  </div>

                  {/* Search & Purge Bar */}
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
                    <div className="flex gap-1.5">
                      <input
                        type="text"
                        placeholder="Search lines..."
                        value={fileSearchQuery}
                        onChange={(e) => setFileSearchQuery(e.target.value)}
                        className="flex-1 h-8 rounded-md border border-input bg-background px-2.5 text-xs"
                      />
                      <Button variant="outline" size="sm" onClick={handleSearchFile} className="h-8 text-xs gap-1">
                        <Search className="h-3.5 w-3.5" />
                        Search
                      </Button>
                    </div>
                    <div className="flex gap-1.5">
                      <input
                        type="text"
                        placeholder="Purge lines matching..."
                        value={filePurgeQuery}
                        onChange={(e) => setFilePurgeQuery(e.target.value)}
                        className="flex-1 h-8 rounded-md border border-input bg-background px-2.5 text-xs"
                      />
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={handlePurgeFileLines}
                        className="h-8 text-xs text-rose-600"
                      >
                        Purge Lines
                      </Button>
                    </div>
                  </div>

                  {fileSearchMatches.length > 0 && (
                    <div className="p-2.5 rounded-md border bg-muted/40 max-h-36 overflow-y-auto text-xs font-mono space-y-1">
                      {fileSearchMatches.map((m) => (
                        <div key={`${m.line_number}-${m.line.slice(0, 20)}`}>
                          <span className="text-primary font-semibold">L{m.line_number}:</span> {m.line}
                        </div>
                      ))}
                    </div>
                  )}

                  <textarea
                    value={fileContentDraft}
                    onChange={(e) => setFileContentDraft(e.target.value)}
                    rows={16}
                    className="w-full rounded-md border border-input bg-background p-3 text-xs font-mono"
                  />
                </CardContent>
              </Card>
            ) : (
              <div className="py-24 text-center text-muted-foreground border rounded-xl bg-card">
                <FileText className="h-8 w-8 mx-auto mb-2 opacity-40" />
                <p className="text-sm font-medium">Select a knowledge file to view, search, edit, or purge.</p>
              </div>
            )}
          </div>
        </div>
      )}

      {/* SMS Pair Mining Modal */}
      {isSmsMinerOpen && (
        <div className="fixed inset-0 z-50 bg-black/50 flex items-center justify-center p-4">
          <div className="bg-background border rounded-xl shadow-lg w-full max-w-2xl max-h-[85vh] flex flex-col">
            <div className="p-4 border-b flex items-center justify-between">
              <div>
                <h3 className="text-sm font-semibold flex items-center gap-2">
                  <MessageSquare className="h-4 w-4 text-primary" />
                  Mine Historical SMS Q&amp;A Pairs
                </h3>
                <p className="text-xs text-muted-foreground">
                  Scrubs PII and dynamic operational facts before distilling reusable proposal candidates.
                </p>
              </div>
              <Button variant="ghost" size="sm" onClick={() => setIsSmsMinerOpen(false)}>
                <X className="h-4 w-4" />
              </Button>
            </div>

            <div className="p-4 space-y-4 overflow-y-auto flex-1">
              <div className="flex flex-wrap items-end gap-3">
                <div className="space-y-1">
                  <label className="text-xs font-medium">Lookback Days</label>
                  <input
                    type="number"
                    min={1}
                    max={365}
                    value={smsLookbackDays}
                    onChange={(e) => setSmsLookbackDays(Number(e.target.value) || 90)}
                    className="w-24 h-8 rounded-md border border-input bg-background px-2 text-xs"
                  />
                </div>
                <div className="space-y-1">
                  <label className="text-xs font-medium">Max Pairs</label>
                  <input
                    type="number"
                    min={1}
                    max={100}
                    value={smsMaxPairs}
                    onChange={(e) => setSmsMaxPairs(Number(e.target.value) || 40)}
                    className="w-24 h-8 rounded-md border border-input bg-background px-2 text-xs"
                  />
                </div>
                <Button size="sm" onClick={handlePreviewSmsPairs} disabled={isMiningPreview} className="h-8 text-xs">
                  {isMiningPreview ? 'Scanning...' : 'Scan SMS History'}
                </Button>
              </div>

              {minedCandidates.length > 0 && (
                <div className="space-y-2">
                  {minedCandidates.map((cand, idx) => {
                    const checked = selectedCandidateIndexes.includes(idx);
                    return (
                      <div key={cand.fingerprint || idx} className="p-3 rounded-lg border bg-card space-y-1.5 text-xs">
                        <div className="flex items-center justify-between gap-2">
                          <label className="flex items-center gap-2 font-semibold cursor-pointer">
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={(e) => {
                                if (e.target.checked) {
                                  setSelectedCandidateIndexes((prev) => [...prev, idx]);
                                } else {
                                  setSelectedCandidateIndexes((prev) => prev.filter((i) => i !== idx));
                                }
                              }}
                            />
                            <Badge variant="secondary" className="text-[10px] font-mono">
                              {cand.category} / {cand.knowledge_kind}
                            </Badge>
                          </label>
                          <span className="font-mono text-[10px] text-muted-foreground">
                            {Math.round(cand.confidence_score * 100)}%
                          </span>
                        </div>
                        <p className="text-muted-foreground">
                          <strong>Q:</strong> {cand.user_query}
                        </p>
                        <p>
                          <strong>A:</strong> {cand.proposed_response}
                        </p>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="p-4 border-t flex items-center justify-end gap-2">
              <Button variant="outline" size="sm" onClick={() => setIsSmsMinerOpen(false)} className="h-8 text-xs">
                Close
              </Button>
              <Button
                size="sm"
                disabled={isImportingPairs || selectedCandidateIndexes.length === 0}
                onClick={handleImportSmsPairs}
                className="h-8 text-xs bg-emerald-600 hover:bg-emerald-700 text-white"
              >
                {isImportingPairs
                  ? 'Importing...'
                  : `Import Selected (${selectedCandidateIndexes.length})`}
              </Button>
            </div>
          </div>
        </div>
      )}

      {/* Provenance & Lifecycle Drawer */}
      <ProvenanceLifecycleDrawer
        isOpen={isDrawerOpen}
        onClose={() => setIsDrawerOpen(false)}
        context={drawerContext}
      />
    </div>
  );
};
