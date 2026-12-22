'use client';

import React, { useState, useEffect, useMemo, useRef, useCallback } from 'react';
import {
  Sparkles,
  Plus,
  ChevronDown,
  ChevronRight,
  CheckCircle2,
  XCircle,
  AlertCircle,
  Terminal,
  Shield,
  FileCode2,
  Check,
  X,
  Loader2,
  FolderPlus,
  PanelRight,
  Package,
  Folder,
  File,
  History,
  Settings as SettingsIcon,
  User,
  ArrowUp,
  Paperclip,
  Code2,
  Unlink,
  Sun,
  Moon,
  Laptop,
  Sliders,
  MessageSquare,
  Calendar,
  Mic,
  AudioLines,
  Volume2,
} from 'lucide-react';
import { Task, AgentDefinition, UserProfile, ApprovalRequestItem, WorkspaceTreeResponse, WorkspaceItem } from '../types';
import { AgentOSClient, ProjectRecord, ConversationRecord } from '../lib/api';
import {ProjectsSidebar} from './ProjectsSidebar';
import { WorkspaceSettings } from '../hooks/useWorkspaceSettings';
import { useTaskEventStream } from '../hooks/useTaskEventStream';
import { EngineeringStream } from './EngineeringStream';
import { parseCreateProjectPrompt } from '../lib/composer';

function RecordedEngineeringTurn(props: React.ComponentProps<typeof EngineeringStream>) {
  const [expanded, setExpanded] = useState(false);
  const [events, setEvents] = useState(props.events);
  const [artifacts, setArtifacts] = useState(props.artifacts);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [offset, setOffset] = useState(0);
  const [hasMore, setHasMore] = useState(true);
  useEffect(() => {
    if (!expanded) return;
    let disposed = false;
    setBusy(true); setError('');
    Promise.all([props.client.getTaskEvents(props.task.task_id, offset, 100), props.client.getTaskArtifacts(props.task.task_id)])
      .then(([page, records]) => {
        if (disposed) return;
        setEvents(previous => Array.from(new Map([...previous, ...page].map(event => [event.event_id, event])).values())
          .sort((a,b) => Date.parse(a.timestamp)-Date.parse(b.timestamp) || a.event_id.localeCompare(b.event_id)));
        setArtifacts(records); setHasMore(page.length === 100);
      }).catch(() => { if (!disposed) setError('Recorded activity could not be loaded. Close and reopen to retry.'); })
      .finally(() => { if (!disposed) setBusy(false); });
    return () => { disposed = true; };
  }, [expanded, offset, props.client, props.task.task_id]);
  return <section>
    <button className="engineering-link text-xs" aria-expanded={expanded} onClick={() => setExpanded(value => !value)}>
      {expanded ? 'Hide recorded activity' : `View recorded activity · ${props.task.status}`}
    </button>
    {expanded && <div className="mt-4">
      {error && <p role="alert">{error}</p>}
      <EngineeringStream {...props} events={events} artifacts={artifacts}/>
      {busy && <p role="status" className="text-xs theme-text-muted">Loading recorded activity…</p>}
      {!busy && !error && hasMore && <button className="engineering-link" onClick={() => setOffset(value => value + 100)}>Load more activity</button>}
    </div>}
  </section>;
}
import { shouldFollowStream, isChangeSummaryRequest, recordedChangeSummary } from '../lib/engineering-stream';
import { ModelSelector } from './ModelSelector';
import { Attachment, ACCEPTED_CONTEXT, readAttachment, shouldSubmit } from '../lib/composer';

interface DashboardViewProps {
  client: AgentOSClient;
  preferences: WorkspaceSettings;
  tasks: Task[];
  agents: AgentDefinition[];
  currentUser: UserProfile | null;
  selectedTaskId?: string | null;
  onRefresh: () => void;
  onSelectTask: (taskId: string) => void;
  onNewTaskClick: () => void;
  onDirectCreateTask?: (instruction: string, priority: number, options?: any) => Promise<void>;
  onNavigateTab?: (tab: string) => void;
  onOpenSettings?: () => void;
  onSignOut?: () => void;
}

export const DashboardView: React.FC<DashboardViewProps> = ({
  client,
  preferences,
  onRefresh,
  currentUser,
  selectedTaskId: initialSelectedTaskId,
  onSignOut,
}) => {
  const [tasks,setTasks] = useState<Task[]>([]);
  const [projects,setProjects] = useState<ProjectRecord[]>([]);
  const [conversations,setConversations] = useState<ConversationRecord[]>([]);
  const [projectId,setProjectId] = useState<string|null>(null);
  const [conversationId,setConversationId] = useState<string|null>(null);
  const [projectBusy,setProjectBusy] = useState(false);
  const [projectError,setProjectError] = useState('');
  const projectEpoch = useRef(0);
  const [submittedTask, setSubmittedTask] = useState<Task|null>(null);
  const [previousTurns,setPreviousTurns] = useState<{task:Task;events:any[];artifacts:any[]}[]>([]);
  const [pendingInstruction,setPendingInstruction] = useState('');
  const [voiceTurns,setVoiceTurns] = useState<{transcript:string;tts_summary:string}[]>([]);
  const [voiceTranscripts,setVoiceTranscripts] = useState<Record<string,string>>({});
  const [changeExplanation,setChangeExplanation] = useState<{question:string;answer:string}|null>(null);
  const [activeTaskId, setActiveTaskId] = useState<string | null>(initialSelectedTaskId || null);
  
  // Accordion state: exactly one open at a time; all collapsed by default
  const [openAccordion, setOpenAccordion] = useState<'profile' | 'visualization' | null>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);

  // Settings Modal (for Approve Permission, Models, Help, About)
  const [settingsModalTab, setSettingsModalTab] = useState<'permission' | 'models' | 'help' | 'about' | null>(null);

  // Project Menu Dropdown above composer
  const [projectMenuOpen, setProjectMenuOpen] = useState(false);
  const projectMenuRef = useRef<HTMLDivElement>(null);

  // Modals & Drawers
  const [showProjectModal, setShowProjectModal] = useState(false);
  const [projectPathInput, setProjectPathInput] = useState('');
  const [projectNameInput, setProjectNameInput] = useState('');
  const [createProjectMode,setCreateProjectMode] = useState(false);
  const [modalLoading, setModalLoading] = useState(false);
  const [modalError, setModalError] = useState<string | null>(null);

  // History Drawer (when clicking Chat History in sidebar)
  const [showHistoryDrawer, setShowHistoryDrawer] = useState(false);

  // Scheduled Tasks Info/Modal
  const [showScheduledModal, setShowScheduledModal] = useState(false);

  // Repository Drawer
  const [showFileDrawer, setShowFileDrawer] = useState(false);
  const [fileTree, setFileTree] = useState<WorkspaceTreeResponse | null>(null);
  const [fileTreeLoading, setFileTreeLoading] = useState(false);
  const [selectedFilePath, setSelectedFilePath] = useState<string | null>(null);
  const [fileContent, setFileContent] = useState<string | null>(null);
  const [fileContentLoading, setFileContentLoading] = useState(false);

  // Project state
  const [connectedPath, setConnectedPath] = useState<string>('');
  const [gitBranch, setGitBranch] = useState<string>('main');
  const [filesCount, setFilesCount] = useState<number>(0);
  const [isDisconnecting, setIsDisconnecting] = useState(false);

  // Approvals & Artifacts
  const [pendingApproval, setPendingApproval] = useState<ApprovalRequestItem | null>(null);
  const [approving, setApproving] = useState(false);
  const [showDiff, setShowDiff] = useState(false);
  const [expandedIssues, setExpandedIssues] = useState<Record<number, boolean>>({});
  const [showRawLogs, setShowRawLogs] = useState(false);
  const [taskArtifacts, setTaskArtifacts] = useState<any[]>([]);

  // Composer state
  const [inputText, setInputText] = useState('');
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isAttaching, setIsAttaching] = useState(false);
  const [composerError, setComposerError] = useState('');
  const [showPlusMenu, setShowPlusMenu] = useState(false);

  // Voice Input (One-shot dictation into composer)
  const [isVoiceInputRecording, setIsVoiceInputRecording] = useState(false);
  const voiceInputRecognitionRef = useRef<any>(null);

  const [isLiveAgentActive, setIsLiveAgentActive] = useState(false);

  // Scroll & Viewport state
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const scrollContainerRef = useRef<HTMLDivElement>(null);
  const [showScrollBottom, setShowScrollBottom] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const plusMenuRef = useRef<HTMLDivElement>(null);

  const [moreProjects, setMoreProjects] = useState(false);
  const [moreConversations, setMoreConversations] = useState(false);
  const loadMoreHistory = async (kind: 'projects' | 'conversations') => {
    const epoch = projectEpoch.current;
    setProjectBusy(true);
    try {
      if (kind === 'projects') {
        const page = await client.projects(projects.length);
        if (epoch !== projectEpoch.current) return;
        setProjects(previous => [...previous, ...page.projects.filter(item => !previous.some(p => p.project_id === item.project_id))]);
        setMoreProjects(page.projects.length === 50);
      } else if (projectId) {
        const page = await client.conversations(projectId, conversations.length);
        if (epoch !== projectEpoch.current) return;
        setConversations(previous => [...previous, ...page.filter(item => !previous.some(c => c.conversation_id === item.conversation_id))]);
        setMoreConversations(page.length === 50);
      }
    } catch { if (epoch === projectEpoch.current) setProjectError('Could not load more history. Please retry.'); }
    finally { if (epoch === projectEpoch.current) setProjectBusy(false); }
  };
  const clearConversation = useCallback(() => {
    setTasks([]);setActiveTaskId(null);setSubmittedTask(null);setPreviousTurns([]);
    setVoiceTurns([]);setVoiceTranscripts({});setTaskArtifacts([]);setPendingApproval(null);
    setInputText('');setAttachments([]);setChangeExplanation(null);setComposerError('');
    setFileTreeLoading(false);setFileContentLoading(false);setFileTree(null);setSelectedFilePath(null);setFileContent(null);setShowFileDrawer(false);
  }, []);
  const openConversation = useCallback(async (project:string, conversation:string, epoch:number) => {
    const records = await client.conversationTasks(project,conversation);
    if(projectEpoch.current!==epoch)return;
    setConversationId(conversation);setTasks(records);
    const latest=records[records.length-1];setActiveTaskId(latest?.task_id||null);
    // Earlier prompts persist; their evidence is loaded only when the user opens a task.
    setPreviousTurns(records.slice(0,-1).map(task=>({task,events:[],artifacts:[]})));
  }, [client]);
  const loadProjects = useCallback(async (activate?:string, requestedConversation?:string) => {
    const epoch=++projectEpoch.current;setProjectBusy(true);setProjectError('');clearConversation();setConversationId(null);setProjectId(null);
    try {
      if(activate)await client.activateProject(activate);
      const result=await client.projects();if(projectEpoch.current!==epoch)return;
      setMoreProjects(result.projects.length===50);setProjects(result.projects);setProjectId(result.active_project_id);
      if(result.active_project_id){
        const selected=result.projects.find(p=>p.project_id===result.active_project_id);
        setConnectedPath(selected?.workspace_path||'');
        const history=await client.conversations(result.active_project_id);if(projectEpoch.current!==epoch)return;
        setConversations(history);setMoreConversations(history.length===50);
        const conversation=requestedConversation||history[0]?.conversation_id;
        if(conversation)await openConversation(result.active_project_id,conversation,epoch);
      }else{setConnectedPath('');setConversations([]);}
    }catch(error:any){if(projectEpoch.current===epoch)setProjectError(error.message||'Project unavailable');}
    finally{if(projectEpoch.current===epoch)setProjectBusy(false);}
  }, [client, clearConversation, openConversation]);
  useEffect(()=>{const epochRef=projectEpoch;void loadProjects();return()=>{epochRef.current++;};},[loadProjects]);
  useEffect(()=>{
    if(!projectId||!conversationId)return;
    let disposed=false;
    const refresh=()=>client.conversationTasks(projectId,conversationId).then(records=>{if(!disposed)setTasks(records);}).catch(()=>{if(!disposed)setProjectError('Conversation refresh failed. Recorded results are not confirmed.');});
    const timer=setInterval(refresh,5000);return()=>{disposed=true;clearInterval(timer);};
  },[client,projectId,conversationId]);

  // Load project info
  const loadProjectInfo = useCallback(async () => {
    try {
      const [info, tree] = await Promise.all([
        client.getWorkspaceInfo().catch(() => null),
        client.getWorkspaceTree('').catch(() => null),
      ]);
      if (info?.root && info.root !== 'workspace') {
        setConnectedPath(info.root);
      } else if (tree?.root && !tree.root.endsWith('workspace')) {
        setConnectedPath(tree.root);
      } else {
        setConnectedPath('');
      }
      if (info?.git_branch) setGitBranch(info.git_branch);
      if (tree?.items) setFilesCount(tree.items.filter((i) => !i.is_dir).length);
    } catch {
      setConnectedPath('');
    }
  }, [client]);



  // Handle active task
  const activeTask = tasks.find((t) => t.task_id === activeTaskId) || (submittedTask?.task_id===activeTaskId?submittedTask:null);
  const token = typeof window !== 'undefined' ? localStorage.getItem('agentos_token') : null;
  const { events: streamEvents, isConnected: isStreaming, error: streamError } = useTaskEventStream(activeTaskId, token);

  const artifactRevision=streamEvents.filter(e=>['PATCH_CREATED','TEST_COMPLETED','DEBUG_DIAGNOSIS_CREATED','SUBTASK_COMPLETED','TASK_COMPLETED','TASK_FAILED'].includes(e.event_type)).map(e=>e.event_id).join('|');
  // Load artifacts
  useEffect(() => {
    if (!activeTaskId) {
      setTaskArtifacts([]);
      return;
    }
    let disposed=false;
    client.getTaskArtifacts(activeTaskId).then(value=>{if(!disposed)setTaskArtifacts(value);}).catch(()=>{if(!disposed)setTaskArtifacts([]);});
    return()=>{disposed=true;};
  }, [activeTaskId, client, artifactRevision]);

  // Check pending approval
  useEffect(() => {
    if (!activeTask) {
      setPendingApproval(null);
      return;
    }
    let disposed = false;
    if (activeTask.status === 'WAITING_APPROVAL' || streamEvents.some((e) => e.event_type === 'APPROVAL_REQUIRED')) {
      client.listApprovals(100).then((list) => {
        const matching = list.find(
          (a) => a.task_id === activeTask.task_id && a.status === 'PENDING'
        );
        if(!disposed)setPendingApproval(matching || null);
      }).catch(() => {});
    } else {
      setPendingApproval(null);
    }
    return()=>{disposed=true;};
  }, [activeTask, streamEvents, client]);

  // Auto-scroll
  useEffect(() => {
    if (!showScrollBottom && messagesEndRef.current) {
      messagesEndRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [streamEvents, activeTask?.status, pendingApproval, showScrollBottom]);

  const handleScroll = () => {
    if (!scrollContainerRef.current) return;
    const { scrollTop, scrollHeight, clientHeight } = scrollContainerRef.current;
    const atBottom = shouldFollowStream(scrollTop, scrollHeight, clientHeight);
    setShowScrollBottom(!atBottom);
  };

  const scrollToBottom = () => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
    setShowScrollBottom(false);
  };

  // Close menus on outside click
  useEffect(() => {
    const handleClickOutside = (e: MouseEvent) => {
      if (plusMenuRef.current && !plusMenuRef.current.contains(e.target as Node)) {
        setShowPlusMenu(false);
      }
      if (projectMenuRef.current && !projectMenuRef.current.contains(e.target as Node)) {
        setProjectMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  // Connect Project action
  const handleConnectProject = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!projectPathInput.trim() || modalLoading) return;
    setModalLoading(true);
    setModalError(null);
    try {
      if(createProjectMode)await client.createProject(projectNameInput.trim(),projectPathInput.trim());
      else await client.setWorkspaceRoot(projectPathInput.trim(), projectNameInput.trim());
      setChangeExplanation(null); setComposerError('');
      setActiveTaskId(null); setSubmittedTask(null); setPreviousTurns([]);setVoiceTurns([]);setVoiceTranscripts({});
      setTaskArtifacts([]); setPendingApproval(null);
      setSelectedFilePath(null); setFileContent(null); setShowFileDrawer(false);
      setInputText(''); setAttachments([]);
      setShowProjectModal(false);
      setProjectPathInput('');
      setProjectNameInput('');
      setFileTree(null);
      await loadProjects();
      onRefresh();
    } catch (err: any) {
      setModalError(err.message || 'Failed to connect project directory.');
    } finally {
      setModalLoading(false);
    }
  };

  // Disconnect Project action
  const handleDisconnectProject = async () => {
    setIsDisconnecting(true);
    setProjectMenuOpen(false);
    try {
      await client.disconnectWorkspace();
      setChangeExplanation(null); setComposerError('');
      setActiveTaskId(null); setSubmittedTask(null); setPreviousTurns([]);setVoiceTurns([]);setVoiceTranscripts({});
      setTaskArtifacts([]); setPendingApproval(null); setShowFileDrawer(false);
      setInputText(''); setAttachments([]);
      setConnectedPath('');
      setGitBranch('main');
      setFilesCount(0);
      setFileTree(null);
      setSelectedFilePath(null);
      setFileContent(null);
      await loadProjects();
      onRefresh();
    } catch (err: any) {
      setComposerError(err.message || 'Could not disconnect. Finish or cancel active tasks first.');
    } finally {
      setIsDisconnecting(false);
    }
  };

  // Open file drawer
  const openFileDrawer = async () => {
    const epoch = projectEpoch.current;
    setShowFileDrawer(true);
    if (fileTree) return;
    setFileTreeLoading(true);
    try {
      const tree = await client.getWorkspaceTree('');
      if (projectEpoch.current === epoch) setFileTree(tree);
    } catch {
      if (projectEpoch.current === epoch) setFileTree(null);
    } finally {
      if (projectEpoch.current === epoch) setFileTreeLoading(false);
    }
  };

  const handleSelectFile = async (item: WorkspaceItem) => {
    if (item.is_dir) return;
    const epoch = projectEpoch.current;
    setSelectedFilePath(item.path);
    setFileContentLoading(true);
    setFileContent(null);
    try {
      const res = await client.getWorkspaceFile(item.path);
      if (projectEpoch.current === epoch) setFileContent(res.content);
    } catch {
      if (projectEpoch.current === epoch) setFileContent('// Unable to read file content.');
    } finally {
      if (projectEpoch.current === epoch) setFileContentLoading(false);
    }
  };

  // Inline approval resolution
  const handleInlineApproval = async (approved: boolean) => {
    if (!pendingApproval) return;
    setApproving(true);
    try {
      await client.resolveApproval(pendingApproval.approval_id, approved);
      setPendingApproval(null);
      onRefresh();
    } catch (err) {
      console.error('Approval resolution failed:', err);
    } finally {
      setApproving(false);
    }
  };

  // Submit task from composer
  const handleSubmitTask = async (textOverride?: string) => {
    const epoch = projectEpoch.current;
    const textToSubmit = (textOverride || inputText).trim();
    if (!textToSubmit || isSubmitting || preferences.busy) return;

    // A request to explain the recorded work is read-only, never a new coding task.
    if (isChangeSummaryRequest(textToSubmit)) {
      if (!activeTaskId) { setComposerError('Select a task before asking about its changes.'); return; }
      // Route explicit natural-language project creation prompts to create-project
    const createProjectIntent = parseCreateProjectPrompt(textToSubmit);
    if (createProjectIntent) {
      if (!createProjectIntent.name) {
        setComposerError('Include a project name, e.g. "Create a project named my-app with FastAPI".');
        return;
      }
      setIsSubmitting(true);
      setChangeExplanation(null);
      setPendingInstruction(textToSubmit);
      setComposerError('');
      try {
        const res = await client.createNewProject(
          createProjectIntent.name,
          '',
          createProjectIntent.instruction,
          createProjectIntent.autoStartTask
        );
        if (projectEpoch.current !== epoch) return;
        setInputText('');
        setAttachments([]);
        setPreviousTurns([]);
        setVoiceTurns([]);
        setVoiceTranscripts({});
        setTaskArtifacts([]);
        setPendingApproval(null);
        setSelectedFilePath(null);
        setFileContent(null);
        setShowFileDrawer(false);
        setFileTree(null);
        await loadProjects();
        if (res?.task_id) {
          setActiveTaskId(res.task_id);
        } else {
          setActiveTaskId(null);
          setSubmittedTask(null);
          const venvNote = res?.venv_created ? ' and activated virtual environment (.venv)' : '';
          setChangeExplanation({
            question: textToSubmit,
            answer: `Project "${res?.project_name || createProjectIntent.name}" created and initialized at ${res?.path || 'your projects directory'}${venvNote}. Waiting for your next instruction.`,
          });
        }
        onRefresh();
        setShowScrollBottom(false);
      } catch (err: any) {
        setComposerError(err?.message || 'Could not create project. Check project name and workspace state.');
      } finally {
        setIsSubmitting(false);
        setPendingInstruction('');
      }
      return;
    }

    setIsSubmitting(true); setComposerError('');
      try {
        const [record,events] = await Promise.all([client.getTask(activeTaskId),client.getTaskEvents(activeTaskId)]);
        setChangeExplanation({question:textToSubmit,answer:recordedChangeSummary(record,events)});
        setInputText('');
      } catch { setComposerError('Recorded task evidence is unavailable. No changes were made.'); }
      finally { setIsSubmitting(false); }
      return;
    }

    // Route explicit natural-language project creation prompts to create-project
    const createProjectIntent = parseCreateProjectPrompt(textToSubmit);
    if (createProjectIntent) {
      if (!createProjectIntent.name) {
        setComposerError('Include a project name, e.g. "Create a project named my-app with FastAPI".');
        return;
      }
      setIsSubmitting(true);
      setChangeExplanation(null);
      setPendingInstruction(textToSubmit);
      setComposerError('');
      try {
        const res = await client.createNewProject(
          createProjectIntent.name,
          '',
          createProjectIntent.instruction,
          createProjectIntent.autoStartTask
        );
        if (projectEpoch.current !== epoch) return;
        setInputText('');
        setAttachments([]);
        setPreviousTurns([]);
        setVoiceTurns([]);
        setVoiceTranscripts({});
        setTaskArtifacts([]);
        setPendingApproval(null);
        setSelectedFilePath(null);
        setFileContent(null);
        setShowFileDrawer(false);
        setFileTree(null);
        await loadProjects();
        if (res?.task_id) {
          setActiveTaskId(res.task_id);
        } else {
          setActiveTaskId(null);
          setSubmittedTask(null);
          const venvNote = res?.venv_created ? ' and activated virtual environment (.venv)' : '';
          setChangeExplanation({
            question: textToSubmit,
            answer: `Project "${res?.project_name || createProjectIntent.name}" created and initialized at ${res?.path || 'your projects directory'}${venvNote}. Waiting for your next instruction.`,
          });
        }
        onRefresh();
        setShowScrollBottom(false);
      } catch (err: any) {
        setComposerError(err?.message || 'Could not create project. Check project name and workspace state.');
      } finally {
        setIsSubmitting(false);
        setPendingInstruction('');
      }
      return;
    }

    setIsSubmitting(true);
    setChangeExplanation(null);
    setPendingInstruction(textToSubmit);
    setComposerError('');
    try {
      const task = await client.createTask(textToSubmit, 1, {
        attachments,
        ...(projectId ? { project_id: projectId, conversation_id: conversationId || undefined } : {}),
      });
      if (projectEpoch.current !== epoch) return;
      setConversationId(projectId ? (task.metadata?.conversation_id || null) : null);
      setTasks(prev=>[...prev,task]);
      if (projectId) {
        client.conversations(projectId).then(records=>{if(projectEpoch.current===epoch)setConversations(records);}).catch(()=>{if(projectEpoch.current===epoch)setProjectError('Could not refresh conversations');});
      }
      setInputText('');
      setAttachments([]);
      if(activeTask)setPreviousTurns(prev=>[...prev,{task:activeTask,events:streamEvents,artifacts:taskArtifacts}]);
      setSubmittedTask(task);
      setActiveTaskId(task.task_id);
      onRefresh();
      setShowScrollBottom(false);
    } catch (err: any) {
      setComposerError(err.message || 'Could not submit request. Please verify model availability.');
    } finally {
      setIsSubmitting(false);
      setPendingInstruction('');
    }
  };

  // 1. VOICE INPUT / DICTATION (Speech-to-Text directly into composer)
  const toggleVoiceInput = () => {
    if (isVoiceInputRecording) {
      if (voiceInputRecognitionRef.current) {
        voiceInputRecognitionRef.current.stop();
      }
      setIsVoiceInputRecording(false);
      return;
    }

    try {
      const SpeechRecognition = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
      if (SpeechRecognition) {
        const recognition = new SpeechRecognition();
        voiceInputRecognitionRef.current = recognition;
        recognition.continuous = false;
        recognition.interimResults = true;
        recognition.onstart = () => {
          setIsVoiceInputRecording(true);
        };
        recognition.onresult = (event: any) => {
          const current = event.resultIndex;
          if (event.results[current].isFinal) {
            setInputText(event.results[current][0].transcript);
            setIsVoiceInputRecording(false);
          }
        };
        recognition.onerror = () => {
          setComposerError('Dictation failed. Check microphone access or type your request.');
          setIsVoiceInputRecording(false);
        };
        recognition.onend = () => {
          setIsVoiceInputRecording(false);
        };
        recognition.start();
      } else {
        setComposerError('Dictation is unavailable in this browser. Use a browser with speech recognition or type your request.');
      }
    } catch {
      setIsVoiceInputRecording(false);
      setComposerError('Unable to start dictation. Check microphone access or type your request.');
    }
  };

  useEffect(() => () => { voiceInputRecognitionRef.current?.abort(); }, []);

  const hasActiveConversation = !!activeTask || !!pendingInstruction || voiceTurns.length > 0;

  return (
    <div className="flex h-screen theme-bg-canvas theme-text-primary font-sans select-none overflow-hidden">
      {/* 1. LOCKED LEFT SIDEBAR (EXACT MATCH & COLLAPSED BY DEFAULT) */}
      <aside className="w-56 border-r theme-border theme-bg-sidebar flex flex-col justify-between shrink-0 z-20 select-none py-4 px-3">
        <div className="space-y-4">
          {/* Top Brand */}
          <div
            onClick={() => {++projectEpoch.current;clearConversation();setConversationId(null);}}
            className="flex items-center space-x-2.5 px-2 cursor-pointer group"
          >
            <div className="text-indigo-600">
              <Sparkles className="w-6 h-6 stroke-[2.2] fill-indigo-50/50" />
            </div>
            <span className="font-bold text-lg theme-text-primary tracking-tight">AgentOS</span>
          </div>

          {/* Primary Sidebar Nav */}
          <nav className="space-y-1">
            <ProjectsSidebar projects={projects} conversations={conversations} activeProject={projectId}
              onMoreProjects={moreProjects?()=>void loadMoreHistory('projects'):undefined}
              onMoreConversations={moreConversations?()=>void loadMoreHistory('conversations'):undefined}
              activeConversation={conversationId} busy={projectBusy || isSubmitting} error={projectError}
              onProject={id=>void loadProjects(id)} onConversation={id=>void loadProjects(undefined,id)}
              onNewProject={()=>setShowProjectModal(true)} onRetry={()=>void loadProjects()}
              onNewConversation={()=>{++projectEpoch.current;clearConversation();setConversationId(null);}}/>

            {/* Scheduled Tasks */}
            <button
              onClick={() => setShowScheduledModal(true)}
              className="w-full flex items-center space-x-2.5 px-3 py-2 theme-text-muted hover:theme-text-primary hover:theme-bg-secondary text-xs font-medium rounded-xl transition-colors"
            >
              <Calendar className="w-4 h-4 text-slate-400" />
              <span>Scheduled Tasks</span>
            </button>
          </nav>

        </div>

        {/* Settings stays anchored below the primary navigation. */}
        <div className="mt-auto pt-4 min-h-0 flex flex-col">
          <div className="px-2 pb-4 shrink-0">
            <div className="w-8 h-1 bg-indigo-500 rounded-full mb-2" />
            <p className="text-[11px] text-slate-400 leading-snug">
              Build Better Software<br />Together
            </p>
          </div>
          {settingsOpen && (
            <div id="sidebar-settings" className="space-y-2 px-1 py-3 text-xs border-t theme-border overflow-y-auto min-h-0 max-h-[60vh]">
            {/* Profile Accordion */}
            <div className="space-y-1">
              <button
                aria-expanded={openAccordion === 'profile'}
                onClick={() => setOpenAccordion(openAccordion === 'profile' ? null : 'profile')}
                className="w-full flex items-center justify-between theme-text-primary font-medium py-1.5 px-2 rounded-lg hover:theme-bg-secondary transition-colors"
              >
                <div className="flex items-center space-x-2">
                  <User className="w-4 h-4 text-slate-400" />
                  <span>Profile</span>
                </div>
                {openAccordion === 'profile' ? (
                  <ChevronDown className="w-3.5 h-3.5 text-slate-400" />
                ) : (
                  <ChevronRight className="w-3.5 h-3.5 text-slate-400" />
                )}
              </button>

              {openAccordion === 'profile' && (
                <div className="pl-6 pt-1 space-y-1.5 theme-text-muted animate-in fade-in duration-100">
                  <div className="text-[11px] font-semibold theme-text-primary truncate">
                    {currentUser?.username || 'User'}
                  </div>
                  <button
                    onClick={onSignOut}
                    className="text-xs text-rose-600 hover:underline block pt-0.5"
                  >
                    Sign out
                  </button>
                </div>
              )}
            </div>

            {/* Visualization Accordion (Theme) */}
            <div className="space-y-1">
              <button
                aria-expanded={openAccordion === 'visualization'}
                onClick={() => setOpenAccordion(openAccordion === 'visualization' ? null : 'visualization')}
                className="w-full flex items-center justify-between theme-text-primary font-medium py-1.5 px-2 rounded-lg hover:theme-bg-secondary transition-colors"
              >
                <div className="flex items-center space-x-2">
                  <Sliders className="w-4 h-4 text-slate-400" />
                  <span>Visualization</span>
                </div>
                {openAccordion === 'visualization' ? (
                  <ChevronDown className="w-3.5 h-3.5 text-slate-400" />
                ) : (
                  <ChevronRight className="w-3.5 h-3.5 text-slate-400" />
                )}
              </button>

              {openAccordion === 'visualization' && (
                <div className="pl-6 pt-1 space-y-2 theme-text-muted animate-in fade-in duration-100">
                  <span className="text-[11px] text-slate-400 font-medium block">Theme</span>
                  <div className="space-y-1.5">
                    <label
                      onClick={() => preferences.setTheme('light')}
                      className="flex items-center justify-between cursor-pointer text-xs group py-0.5"
                    >
                      <div className="flex items-center space-x-2">
                        <Sun className="w-3.5 h-3.5 text-slate-400" />
                        <span className={preferences.theme === 'light' ? 'font-semibold theme-text-primary' : 'theme-text-muted'}>Light</span>
                      </div>
                      <input
                        type="radio"
                        name="theme"
                        checked={preferences.theme === 'light'}
                        onChange={() => preferences.setTheme('light')}
                        className="accent-indigo-600 w-3.5 h-3.5"
                      />
                    </label>

                    <label
                      onClick={() => preferences.setTheme('dark')}
                      className="flex items-center justify-between cursor-pointer text-xs group py-0.5"
                    >
                      <div className="flex items-center space-x-2">
                        <Moon className="w-3.5 h-3.5 text-slate-400" />
                        <span className={preferences.theme === 'dark' ? 'font-semibold theme-text-primary' : 'theme-text-muted'}>Dark</span>
                      </div>
                      <input
                        type="radio"
                        name="theme"
                        checked={preferences.theme === 'dark'}
                        onChange={() => preferences.setTheme('dark')}
                        className="accent-indigo-600 w-3.5 h-3.5"
                      />
                    </label>

                    <label
                      onClick={() => preferences.setTheme('system')}
                      className="flex items-center justify-between cursor-pointer text-xs group py-0.5"
                    >
                      <div className="flex items-center space-x-2">
                        <Laptop className="w-3.5 h-3.5 text-slate-400" />
                        <span className={preferences.theme === 'system' ? 'font-semibold theme-text-primary' : 'theme-text-muted'}>System</span>
                      </div>
                      <input
                        type="radio"
                        name="theme"
                        checked={preferences.theme === 'system'}
                        onChange={() => preferences.setTheme('system')}
                        className="accent-indigo-600 w-3.5 h-3.5"
                      />
                    </label>
                  </div>
                </div>
              )}
            </div>

              <div className="pl-3 pt-2 space-y-3 theme-text-muted border-t theme-border">
                  <button
                    onClick={() => setSettingsModalTab('permission')}
                    className="flex items-center space-x-2 hover:text-indigo-600 text-xs w-full text-left"
                  >
                    <span className="w-1.5 h-1.5 rounded-full bg-slate-400" />
                    <span>Approve Permission</span>
                  </button>
                  <button
                    onClick={() => setSettingsModalTab('models')}
                    className="flex items-center space-x-2 hover:text-indigo-600 text-xs w-full text-left"
                  >
                    <span className="w-1.5 h-1.5 rounded-full bg-slate-400" />
                    <span>Models</span>
                  </button>
                  <button
                    onClick={() => setSettingsModalTab('help')}
                    className="flex items-center space-x-2 hover:text-indigo-600 text-xs w-full text-left"
                  >
                    <span className="w-1.5 h-1.5 rounded-full bg-slate-400" />
                    <span>Help</span>
                  </button>
                  <button
                    onClick={() => setSettingsModalTab('about')}
                    className="flex items-center space-x-2 hover:text-indigo-600 text-xs w-full text-left"
                  >
                    <span className="w-1.5 h-1.5 rounded-full bg-slate-400" />
                    <span>About</span>
                  </button>
              </div>
            </div>
          )}
          <button
            type="button"
            aria-expanded={settingsOpen}
            aria-controls="sidebar-settings"
            onClick={() => setSettingsOpen(!settingsOpen)}
            className="w-full shrink-0 flex items-center justify-between theme-text-primary font-medium text-xs py-2 px-3 rounded-xl hover:theme-bg-secondary transition-colors"
          >
            <span className="flex items-center gap-2">
              <SettingsIcon className="w-4 h-4 text-slate-400" />
              Settings
            </span>
            {settingsOpen ? <ChevronDown className="w-3.5 h-3.5 text-slate-400" /> : <ChevronRight className="w-3.5 h-3.5 text-slate-400" />}
          </button>
        </div>
      </aside>

      {/* 2. MAIN WORK SURFACE */}
      <main className="flex-1 flex flex-col h-screen relative theme-bg-canvas overflow-hidden">
        {/* Scrollable Conversation Canvas */}
        <div
          ref={scrollContainerRef}
          onScroll={handleScroll}
          className="flex-1 overflow-y-auto flex flex-col items-center px-4 md:px-8 py-8"
        >
          <div className="w-full max-w-3xl flex-1 flex flex-col justify-between min-h-0">
            {!hasActiveConversation ? (
              /* LOCKED EMPTY STATE: Sparkle + "Ask anything" centered with generous whitespace */
              <div className="flex-1 flex flex-col items-center justify-center text-center space-y-4 my-auto animate-in fade-in duration-200">
                <div className="text-indigo-600 mb-1">
                  <Sparkles className="w-16 h-16 stroke-[1.8] fill-indigo-50/30" />
                </div>
                <h1 className="text-3xl font-bold theme-text-primary tracking-tight">
                  Ask anything
                </h1>
                <p className="text-sm theme-text-muted max-w-md leading-relaxed">
                  Build, test, debug, and improve your project with AgentOS.
                </p>
              </div>
            ) : (
              /* LIVE CONVERSATION STREAM */
              <div className="space-y-6 pb-32">
                {voiceTurns.map((turn,index)=><section key={index} className="space-y-3" aria-label="Live voice conversation"><div className="flex justify-end"><p className="theme-bg-secondary rounded-2xl px-4 py-3 text-sm max-w-xl">{turn.transcript}</p></div><p className="text-sm theme-text-primary">{turn.tts_summary}</p></section>)}
                {previousTurns.map(turn=><div key={turn.task.task_id} className="space-y-4"><div className="flex justify-end"><p className="theme-bg-secondary rounded-2xl px-4 py-3 text-sm max-w-xl">{voiceTranscripts[turn.task.task_id] || turn.task.instruction}</p></div><RecordedEngineeringTurn task={tasks.find(t=>t.task_id===turn.task.task_id)||turn.task} events={turn.events} artifacts={turn.artifacts} approval={null} isStreaming={false} client={client} userRole={currentUser?.role} onResolved={onRefresh} onViewFile={path=>{void openFileDrawer();void handleSelectFile({path,is_dir:false,name:path} as WorkspaceItem);}}/></div>)}
                {/* User Message Bubble */}
                <div className="flex items-start space-x-3 justify-end">
                  <div className="max-w-xl theme-bg-secondary theme-text-primary rounded-2xl px-4 py-3 text-sm font-medium leading-relaxed shadow-2xs border theme-border-subtle">
                    {activeTask ? voiceTranscripts[activeTask.task_id] || activeTask.instruction : pendingInstruction}
                  </div>
                </div>

                {/* AgentOS Execution & Diagnostic Response */}
                <div className="flex items-start space-x-3.5">
                  <div className="w-7 h-7 rounded-lg bg-indigo-600 flex items-center justify-center text-white shrink-0 mt-0.5 shadow-2xs">
                    <Sparkles className="w-4 h-4" />
                  </div>

                  <div className="flex-1 space-y-4 min-w-0">
                    {activeTask && <EngineeringStream task={activeTask} events={streamEvents} artifacts={taskArtifacts} approval={pendingApproval} isStreaming={isStreaming} streamError={streamError} client={client} userRole={currentUser?.role} onResolved={()=>{setPendingApproval(null);onRefresh();}} onViewFile={path=>{void openFileDrawer();void handleSelectFile({path,is_dir:false,name:path} as WorkspaceItem);}}/>}
                    {!activeTask && pendingInstruction && <p className="flex items-center gap-2 text-sm" role="status"><Loader2 size={14} className="animate-spin motion-reduce:animate-none"/>Submitting request…</p>}
                  </div>
                </div>

                {changeExplanation&&<section aria-label="Explanation from recorded evidence" className="space-y-3"><p className="theme-bg-secondary rounded-2xl px-4 py-3 text-sm">{changeExplanation.question}</p><pre className="whitespace-pre-wrap break-words text-sm theme-text-primary">{changeExplanation.answer}</pre></section>}
                <div ref={messagesEndRef} />
              </div>
            )}
          </div>
        </div>

        {/* Floating Jump to Latest Button */}
        {showScrollBottom && (
          <button
            onClick={scrollToBottom}
            className="fixed bottom-36 left-1/2 transform -translate-x-1/2 px-3.5 py-1.5 bg-slate-900/90 hover:bg-slate-900 text-white text-xs font-medium rounded-full shadow-lg backdrop-blur-xs flex items-center space-x-1.5 animate-in fade-in zoom-in-95 transition-all z-30"
          >
            <ChevronDown className="w-3.5 h-3.5" />
            <span>Jump to latest</span>
          </button>
        )}

        {/* 3. LOCKED COMMAND COMPOSER & PROJECT CONTROL ABOVE IT */}
        <div className="w-full max-w-3xl mx-auto px-4 pb-6 pt-1 z-20 shrink-0">
          {/* Voice Input recording indicator banner */}
          {isVoiceInputRecording && (
            <div className="mb-2 p-2 bg-rose-500/10 border border-rose-500/30 rounded-xl flex items-center space-x-2 text-xs text-rose-600 animate-pulse">
              <Mic className="w-3.5 h-3.5" />
              <span>Listening for voice input... Speak now, text will appear in composer.</span>
            </div>
          )}

          {/* Project Button strictly ABOVE composer upper-left edge */}
          <div className="mb-2 relative inline-block" ref={projectMenuRef}>
            <button
              type="button"
              onClick={() => setProjectMenuOpen(!projectMenuOpen)}
              className="flex items-center space-x-2 px-3 py-1.5 theme-bg-surface border theme-border rounded-xl text-xs font-medium theme-text-primary shadow-2xs hover:theme-bg-secondary transition-colors"
            >
              <Folder className="w-4 h-4 text-indigo-600" />
              <span className={!connectedPath && !projectId ? 'text-amber-600' : ''}>
                {connectedPath ? connectedPath.split(/[\\/]/).pop() : projectId ? 'Project' : 'No project'}
              </span>
              <ChevronDown className="w-3.5 h-3.5 text-slate-400" />
            </button>

            {/* Project Dropdown Menu */}
            {projectMenuOpen && (
              <div className="absolute left-0 bottom-full mb-1.5 w-48 theme-bg-surface border theme-border rounded-xl shadow-xl p-1.5 space-y-0.5 z-40 animate-in fade-in zoom-in-95 duration-100">
                <button
                  type="button"
                  onClick={() => {
                    setProjectMenuOpen(false);
                    setShowProjectModal(true);
                  }}
                  className="w-full flex items-center space-x-2 px-2.5 py-1.5 text-left text-xs theme-text-primary hover:theme-bg-secondary rounded-lg transition-colors"
                >
                  <FolderPlus className="w-3.5 h-3.5 text-indigo-600" />
                  <span>{connectedPath ? 'Change Project' : 'Connect Project'}</span>
                </button>

                {connectedPath && (
                  <>
                    <button
                      type="button"
                      onClick={() => {
                        setProjectMenuOpen(false);
                        openFileDrawer();
                      }}
                      className="w-full flex items-center space-x-2 px-2.5 py-1.5 text-left text-xs theme-text-primary hover:theme-bg-secondary rounded-lg transition-colors"
                    >
                      <Folder className="w-3.5 h-3.5 text-slate-400" />
                      <span>Browse Repository</span>
                    </button>

                    <button
                      type="button"
                      disabled={isDisconnecting}
                      onClick={handleDisconnectProject}
                      className="w-full flex items-center space-x-2 px-2.5 py-1.5 text-left text-xs text-rose-600 hover:bg-rose-500/10 rounded-lg transition-colors border-t theme-border mt-1"
                    >
                      {isDisconnecting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Unlink className="w-3.5 h-3.5" />}
                      <span>Disconnect Project</span>
                    </button>
                  </>
                )}
              </div>
            )}
          </div>

          {/* Locked Main Composer Box (Clean: Only [+] on left, Model / 🎙 / Live / Send on right) */}
          <div className="workspace-composer relative theme-bg-surface border theme-border rounded-2xl shadow-xl shadow-black/5 p-3.5 focus-within:border-indigo-400 focus-within:ring-2 focus-within:ring-indigo-400/10 transition-all">
            {/* Attached file chips */}
            {attachments.length > 0 && (
              <div className="flex flex-wrap gap-1.5 pb-2 border-b theme-border-subtle">
                {attachments.map((a, i) => (
                  <span
                    key={i}
                    className="inline-flex items-center space-x-1 px-2 py-0.5 bg-indigo-500/10 border border-indigo-500/20 text-indigo-600 rounded-md text-[11px] font-mono"
                  >
                    <FileCode2 className="w-3 h-3" />
                    <span className="max-w-[120px] truncate">{a.name}</span>
                    <button
                      type="button"
                      onClick={() => setAttachments(attachments.filter((_, j) => j !== i))}
                      className="p-0.5 hover:text-rose-600 text-slate-400"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  </span>
                ))}
              </div>
            )}

            {/* Main Textarea */}
            <textarea
              value={inputText}
              disabled={isSubmitting}
              onChange={(e) => {
                setInputText(e.target.value);
                e.target.style.height = 'auto';
                e.target.style.height = Math.min(180, e.target.scrollHeight) + 'px';
              }}
              onKeyDown={(e) => {
                if (shouldSubmit(e.key, e.shiftKey, e.nativeEvent.isComposing)) {
                  e.preventDefault();
                  void handleSubmitTask();
                }
              }}
              placeholder="Ask anything..."
              rows={2}
              className="w-full bg-transparent text-sm theme-text-primary placeholder:text-slate-400 outline-none resize-none leading-relaxed min-h-[48px] pt-1"
            />

            {/* Bottom Toolbar: Left ONLY [+] | Right: Model Selector, 🎙 Mic, Live Agent, Send */}
            <div className="flex flex-wrap gap-2 items-center justify-between pt-2 border-t theme-border-subtle">
              {/* Left Group: ONLY [+] Button */}
              <div className="relative" ref={plusMenuRef}>
                <button
                  type="button"
                  onClick={() => setShowPlusMenu(!showPlusMenu)}
                  className="w-7 h-7 rounded-full theme-bg-secondary hover:theme-border theme-text-muted hover:theme-text-primary flex items-center justify-center transition-colors border theme-border"
                  title="Attach file, Browse repository, Add context"
                  aria-label="Actions menu"
                >
                  <Plus className="w-4 h-4" />
                </button>

                {/* + Menu Popover */}
                {showPlusMenu && (
                  <div className="absolute left-0 bottom-full mb-2 w-48 theme-bg-surface border theme-border rounded-xl shadow-xl p-1.5 space-y-0.5 z-40 animate-in fade-in zoom-in-95 duration-100">
                    <button
                      type="button"
                      onClick={() => {
                        setShowPlusMenu(false);
                        fileInputRef.current?.click();
                      }}
                      className="w-full flex items-center space-x-2 px-2.5 py-1.5 text-left text-xs theme-text-primary hover:theme-bg-secondary rounded-lg transition-colors"
                    >
                      <Paperclip className="w-3.5 h-3.5 text-slate-400" />
                      <span>Attach File</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setShowPlusMenu(false);
                        openFileDrawer();
                      }}
                      className="w-full flex items-center space-x-2 px-2.5 py-1.5 text-left text-xs theme-text-primary hover:theme-bg-secondary rounded-lg transition-colors"
                    >
                      <Folder className="w-3.5 h-3.5 text-slate-400" />
                      <span>Browse Repository</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setShowPlusMenu(false);
                        fileInputRef.current?.click();
                      }}
                      className="w-full flex items-center space-x-2 px-2.5 py-1.5 text-left text-xs theme-text-primary hover:theme-bg-secondary rounded-lg transition-colors"
                    >
                      <Code2 className="w-3.5 h-3.5 text-slate-400" />
                      <span>Add Context File</span>
                    </button>
                  </div>
                )}

                <input
                  ref={fileInputRef}
                  hidden
                  type="file"
                  accept={ACCEPTED_CONTEXT}
                  multiple
                  onChange={async (e) => {
                    const files = Array.from(e.target.files ?? []);
                    e.target.value = '';
                    setIsAttaching(true);
                    setComposerError('');
                    try {
                      const added = await Promise.all(files.map(readAttachment));
                      const next = [...attachments, ...added];
                      if (next.length > 4 || next.reduce((n, a) => n + new TextEncoder().encode(a.content).length, 0) > 65536) {
                        throw Error('Use at most four files totaling 64 KB.');
                      }
                      setAttachments(next);
                    } catch (err: any) {
                      setComposerError(err.message || 'Attachment rejected.');
                    } finally {
                      setIsAttaching(false);
                    }
                  }}
                />
              </div>

              {/* Right Group: Model Selector | 🎙 Mic (Voice Input) | Live Agent | Send */}
              <div className="flex flex-wrap items-center gap-2">
                {/* Model Selector pill */}
                <div className="theme-bg-secondary border theme-border rounded-full px-2 py-0.5 text-xs theme-text-primary">
                  <ModelSelector preferences={preferences} disabled={isSubmitting} />
                </div>

                {/* Microphone Icon Button (Voice Input / Dictation) */}
                <button
                  type="button"
                  onClick={toggleVoiceInput}
                  disabled={isLiveAgentActive}
                  className={`w-8 h-8 rounded-full flex items-center justify-center border transition-all ${
                    isVoiceInputRecording
                      ? 'bg-rose-500/20 border-rose-500 text-rose-600 animate-pulse'
                      : 'theme-bg-surface theme-border theme-text-muted hover:theme-text-primary hover:theme-bg-secondary'
                  }`}
                  title="Voice Input (dictate into composer)"
                  aria-label="Voice Input"
                >
                  <Mic className="w-4 h-4" />
                </button>

                {/* Circular Send Button */}
                {isAttaching && (
                  <span className="flex items-center gap-1 text-[11px] theme-text-muted">
                    <Loader2 className="w-3 h-3 animate-spin" />
                    Reading…
                  </span>
                )}
                <button
                  type="button"
                  disabled={!inputText.trim() || isSubmitting || isAttaching || preferences.busy || projectBusy}
                  onClick={() => handleSubmitTask()}
                  className="w-8 h-8 rounded-full bg-indigo-600 hover:bg-indigo-700 disabled:opacity-30 disabled:hover:bg-indigo-600 text-white flex items-center justify-center transition-all shadow-md shrink-0"
                  title="Send"
                  aria-label="Send"
                >
                  {isSubmitting ? <Loader2 className="w-4 h-4 animate-spin" /> : <ArrowUp className="w-4 h-4" />}
                </button>
              </div>
            </div>

            {(activeTask?.status==='PAUSED' && streamEvents.some(e=>e.event_type==='MODEL_POOL_EXHAUSTED') || !activeTaskId && preferences.models?.active_model==='AGENTOS_AUTO' && preferences.models?.cloud_status==='CLOUD_POOL_EXHAUSTED') && (
              <div role="alert" className="text-xs theme-text-primary mt-2">
                <p>AgentOS cloud capacity is currently unavailable. Select a local model to continue.</p>
                <button type="button" onClick={()=>document.querySelector<HTMLButtonElement>('[aria-label="Active AI model"]')?.click()}>Select Local Model</button>
                {activeTask?.status==='PAUSED' && <button type="button" disabled={isSubmitting} onClick={async()=>{setIsSubmitting(true);try{await client.resumeModelTask(activeTask.task_id);onRefresh();}catch{setComposerError('Could not resume from the saved model checkpoint.');}finally{setIsSubmitting(false);}}}>Continue with selected model</button>}
                <button type="button" disabled={isSubmitting} onClick={async()=>{if(!await preferences.select('AGENTOS_AUTO'))return;await preferences.refresh();if(activeTask?.status==='PAUSED'){setIsSubmitting(true);try{await client.resumeModelTask(activeTask.task_id);onRefresh();}catch{setComposerError('Cloud capacity remains unavailable.');}finally{setIsSubmitting(false);}}}}>Retry Cloud</button>
              </div>
            )}

            {composerError && (
              <p className="text-xs text-rose-600 pt-1.5" role="alert">
                {composerError}
              </p>
            )}
          </div>
        </div>
      </main>

      {/* 5. SCHEDULED TASKS MODAL */}
      {showScheduledModal && (
        <div className="fixed inset-0 bg-black/40 backdrop-blur-xs flex items-center justify-center z-50 p-4">
          <div className="theme-bg-surface rounded-3xl border theme-border shadow-2xl max-w-md w-full p-6 space-y-4 animate-in fade-in zoom-in-95 duration-100">
            <div className="flex items-center justify-between border-b theme-border pb-3">
              <div className="flex items-center space-x-2.5">
                <Calendar className="w-5 h-5 text-indigo-600" />
                <h3 className="text-sm font-bold theme-text-primary">Scheduled Tasks</h3>
              </div>
              <button
                onClick={() => setShowScheduledModal(false)}
                className="p-1 theme-text-muted hover:theme-text-primary rounded-lg"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="text-xs theme-text-muted leading-relaxed space-y-2">
              <p>Autonomous task scheduling and recurring maintenance workflows are supported in the AgentOS runtime.</p>
              <p className="text-slate-400">No scheduled background cron jobs are currently active in this workspace.</p>
            </div>
            <div className="flex justify-end pt-2">
              <button
                onClick={() => setShowScheduledModal(false)}
                className="px-4 py-2 theme-bg-secondary hover:theme-border theme-text-primary text-xs font-semibold rounded-xl"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 6. REPOSITORY BROWSER DRAWER */}
      {showFileDrawer && (
        <div className="fixed inset-0 z-50 flex justify-end bg-black/30 backdrop-blur-2xs" onClick={() => setShowFileDrawer(false)}>
          <div
            className="w-full max-w-sm h-full theme-bg-surface border-l theme-border shadow-2xl flex flex-col animate-in slide-in-from-right duration-150"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="h-13 px-4 flex items-center justify-between border-b theme-border shrink-0">
              <div className="flex items-center space-x-2">
                <PanelRight className="w-4 h-4 text-indigo-600" />
                <span className="text-sm font-bold theme-text-primary">Browse Files</span>
                {connectedPath && (
                  <span className="text-[11px] font-mono theme-text-muted truncate max-w-[150px]">
                    {connectedPath.split(/[/\\]/).pop()}
                  </span>
                )}
              </div>
              <button
                onClick={() => setShowFileDrawer(false)}
                className="p-1.5 theme-text-muted hover:theme-text-primary rounded-lg transition-colors"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-3">
              {fileTreeLoading ? (
                <div className="flex items-center space-x-2 text-xs theme-text-muted p-4">
                  <Loader2 className="w-4 h-4 animate-spin text-indigo-600" />
                  <span>Loading workspace tree…</span>
                </div>
              ) : fileTree?.items && fileTree.items.length > 0 ? (
                <div className="space-y-0.5">
                  {fileTree.items.slice(0, 200).map((item, idx) => (
                    <button
                      key={idx}
                      onClick={() => handleSelectFile(item)}
                      className={`w-full flex items-center space-x-2 px-2 py-1.5 rounded-lg text-left text-xs transition-colors ${
                        selectedFilePath === item.path
                          ? 'bg-indigo-500/10 text-indigo-600 font-medium'
                          : 'theme-text-primary hover:theme-bg-secondary'
                      }`}
                      style={{ paddingLeft: `${(item.depth || 0) * 12 + 8}px` }}
                    >
                      {item.is_dir ? (
                        <Folder className="w-3.5 h-3.5 text-amber-500 shrink-0" />
                      ) : (
                        <File className="w-3.5 h-3.5 text-slate-400 shrink-0" />
                      )}
                      <span className="truncate font-mono">{item.name}</span>
                    </button>
                  ))}
                </div>
              ) : (
                <p className="text-xs theme-text-muted p-4">No files found.</p>
              )}
            </div>

            {selectedFilePath && (
              <div className="border-t theme-border shrink-0 max-h-64 flex flex-col">
                <div className="px-3 py-2 theme-bg-secondary border-b theme-border flex items-center justify-between">
                  <span className="text-[11px] font-mono theme-text-muted truncate">{selectedFilePath.split(/[/\\]/).slice(-2).join('/')}</span>
                  {fileContentLoading && <Loader2 className="w-3.5 h-3.5 animate-spin text-indigo-600 shrink-0" />}
                </div>
                <pre className="flex-1 overflow-auto p-3 theme-code-block text-[11px] font-mono leading-relaxed">
                  {fileContent ?? 'Loading…'}
                </pre>
              </div>
            )}
          </div>
        </div>
      )}

      {/* 7. CONNECT PROJECT MODAL */}
      {showProjectModal && (
        <div className="fixed inset-0 bg-black/40 backdrop-blur-xs flex items-center justify-center z-50 p-4">
          <div className="theme-bg-surface rounded-3xl border theme-border shadow-2xl max-w-md w-full p-6 space-y-4 animate-in fade-in zoom-in-95 duration-100">
            <div className="flex items-center justify-between border-b theme-border pb-3">
              <div className="flex items-center space-x-2.5">
                <div className="w-8 h-8 rounded-xl bg-indigo-500/10 border border-indigo-500/20 flex items-center justify-center text-indigo-600">
                  <FolderPlus className="w-4 h-4" />
                </div>
                <div>
                  <h3 className="text-sm font-bold theme-text-primary">{createProjectMode?'Create Project':'Connect Project'}</h3>
                  <p className="text-xs theme-text-muted">Attach a repository directory to workspace</p>
                </div>
              </div>
              <button
                onClick={() => setShowProjectModal(false)}
                className="p-1 theme-text-muted hover:theme-text-primary rounded-lg transition-colors"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <form onSubmit={handleConnectProject} className="space-y-4">
              <div className="flex gap-2 text-xs"><button type="button" aria-pressed={!createProjectMode} onClick={()=>setCreateProjectMode(false)} className="px-3 py-2 border theme-border rounded-lg">Connect existing</button><button type="button" aria-pressed={createProjectMode} onClick={()=>setCreateProjectMode(true)} className="px-3 py-2 border theme-border rounded-lg">Create new</button></div>
              <label className="block text-xs">Project name {createProjectMode?'':'(optional)'}<input aria-label="Project name" required={createProjectMode} value={projectNameInput} onChange={e=>setProjectNameInput(e.target.value)} className="block mt-1 w-full theme-bg-secondary border theme-border rounded-lg p-2"/></label>
              <div className="space-y-1">
                <label htmlFor="project-directory" className="text-xs font-bold theme-text-primary">{createProjectMode?'Parent directory':'Project directory'}</label>
                <input
                  type="text"
                  required
                  id="project-directory" placeholder="Absolute path to an external project directory"
                  value={projectPathInput}
                  onChange={(e) => setProjectPathInput(e.target.value)}
                  className="w-full theme-bg-secondary border theme-border rounded-xl px-3.5 py-2 text-xs font-mono focus:outline-none focus:ring-1 focus:ring-indigo-500 theme-text-primary"
                />
              </div>

              {modalError && (
                <div className="p-3 bg-rose-500/10 border border-rose-500/20 rounded-xl flex items-start space-x-2 text-xs text-rose-600">
                  <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                  <span>{modalError}</span>
                </div>
              )}

              <div className="flex items-center justify-end space-x-2 pt-2">
                <button
                  type="button"
                  onClick={() => setShowProjectModal(false)}
                  className="px-4 py-2 text-xs font-medium theme-text-muted hover:theme-bg-secondary rounded-xl transition-colors"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={!projectPathInput.trim() || modalLoading}
                  className="flex items-center space-x-1.5 px-4 py-2 bg-indigo-600 hover:bg-indigo-700 disabled:opacity-50 text-white rounded-xl text-xs font-semibold shadow-xs transition-all"
                >
                  {modalLoading && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                  <span>{createProjectMode?'Create Project':'Connect Project'}</span>
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* 8. SETTINGS SUB-MODAL (Approve Permission / Models / Help / About) */}
      {settingsModalTab && (
        <div className="fixed inset-0 bg-black/40 backdrop-blur-xs flex items-center justify-center z-50 p-4">
          <div className="theme-bg-surface rounded-3xl border theme-border shadow-2xl max-w-lg w-full p-6 space-y-4 animate-in fade-in zoom-in-95 duration-100">
            <div className="flex items-center justify-between border-b theme-border pb-3">
              <h3 className="text-sm font-bold theme-text-primary capitalize">
                {settingsModalTab === 'permission' ? 'Approve Permission' : settingsModalTab === 'models' ? 'AI Models Configuration' : settingsModalTab === 'help' ? 'AgentOS Help & Documentation' : 'About AgentOS'}
              </h3>
              <button
                onClick={() => setSettingsModalTab(null)}
                className="p-1 theme-text-muted hover:theme-text-primary rounded-lg"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {settingsModalTab === 'permission' && (
              <div className="space-y-3 text-xs theme-text-muted">
                <p>AgentOS Human-in-the-Loop Security Gate strictly requires human approval for all file modifications and destructive shell executions.</p>
                <div className="p-3 bg-indigo-500/10 border border-indigo-500/20 rounded-xl text-indigo-600 font-medium">
                  Status: Mandatory Gating Enabled (High-risk actions require interactive authorization).
                </div>
              </div>
            )}

            {settingsModalTab === 'models' && (
              <div className="space-y-3 text-xs theme-text-muted">
                <p>Configure and verify healthy local Ollama models.</p>
                <div className="space-y-2">
                  <ModelSelector preferences={preferences} />
                  {preferences.models?.models.map((m) => (
                    <div key={m.name} className="flex items-center justify-between p-2 theme-bg-secondary border theme-border rounded-lg">
                      <span className="font-mono theme-text-primary">{m.name}</span>
                      <span className="text-[10px] px-2 py-0.5 theme-bg-surface rounded border theme-border theme-text-muted">{m.status}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {settingsModalTab === 'help' && (
              <div className="space-y-2 text-xs theme-text-muted leading-relaxed">
                <p><strong className="theme-text-primary">Commands:</strong> Ask AgentOS to run tests, diagnose issues, prepare patches, or review repositories.</p>
                <p><strong className="theme-text-primary">Voice Input:</strong> Click the microphone icon to dictate your instruction into the composer, edit it, and press Send.</p>
                <p><strong className="theme-text-primary">Projects:</strong> Connect existing software directories via the Project dropdown above the command composer, or prompt &ldquo;Create a project named my-app ...&rdquo;.</p>
              </div>
            )}

            {settingsModalTab === 'about' && (
              <div className="space-y-2 text-xs theme-text-muted">
                <div className="flex items-center space-x-2">
                  <Sparkles className="w-5 h-5 text-indigo-600" />
                  <span className="font-bold text-sm theme-text-primary">AgentOS v0.3.0</span>
                </div>
                <p>A secure, autonomous AI Software Engineering Operating System.</p>
                <p className="text-[11px] text-slate-400">Powered by Google DeepMind Advanced Agentic Architecture.</p>
              </div>
            )}

            <div className="flex justify-end pt-2">
              <button
                onClick={() => setSettingsModalTab(null)}
                className="px-4 py-2 theme-bg-secondary hover:theme-border theme-text-primary text-xs font-semibold rounded-xl"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
