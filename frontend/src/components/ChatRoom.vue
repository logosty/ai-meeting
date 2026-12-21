<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { renderSafeMarkdown } from "../safeMarkdown";

interface ChatChannel {
  channel_id: string;
  name: string;
  description: string;
  created_at: string;
  active_members: number;
  active_threads: number;
  host_seat?: string;
}

interface ChatMember {
  member_id: string;
  seat: string;
  display_name: string;
  role_hint: string;
  adapter_type: string;
  online_status: "ONLINE" | "WORKING" | "STALE" | "OFFLINE";
  idle_seconds: number;
  empty_waits: number;
  last_seen: string;
  wakeup_prompt: string;
  protected?: boolean;
  invite_pending?: boolean;
  is_host?: boolean;
  tags?: string[];
}

interface JoinGuide {
  seat: string;
  display_name: string;
  role_hint: string;
  prompt: string;
  tags?: string[];
  removed?: boolean;
  protected?: boolean;
  invite_pending?: boolean;
}

interface RemovedSeat {
  seat: string;
  display_name: string;
  role_hint: string;
  removed_member_id: string;
  invite_pending: boolean;
  removed_at: string;
  invited_at: string;
}

interface ThreadTask {
  assignee_seat: string;
  phase: string;
  state: string;
}

interface ChatThread {
  thread_id: string;
  kind: "DELEGATE" | "QA" | "DISCUSS" | "REVIEW" | "BLIND";
  topic: string;
  target_path: string;
  host_seat: string | null;
  participants: string[];
  phase: string;
  status: "ACTIVE" | "DONE" | "CANCELLED";
  round_num: number;
  summary_md: string;
  created_at: string;
  closed_at: string | null;
  tasks: ThreadTask[];
  offline_pending?: string[];
}

interface ChatMessage {
  seq: number;
  thread_id: string | null;
  sender_type: "USER" | "AI" | "SYSTEM";
  sender_seat: string;
  sender_name: string;
  msg_type: string;
  visibility: "PUBLIC" | "PRIVATE";
  target_seats: string[];
  content: string;
  meta: Record<string, any>;
  created_at: string;
}

interface ChatArchive {
  archive_id: string;
  channel_id: string;
  up_to_seq: number;
  first_seq: number | null;
  last_seq: number | null;
  message_count: number;
  created_at: string;
}

const props = defineProps<{
  api: <T = any>(path: string, init?: RequestInit) => Promise<T>;
  copyText: (text: string, label?: string, requireCopy?: boolean) => Promise<void>;
  askConfirm: (title: string, impact: string, fn: () => Promise<void>) => void;
  refreshTick: number;
}>();

const initialChannel = new URLSearchParams(window.location.search).get("channel") || "lobby";
const channelId = ref(initialChannel);
const channels = ref<ChatChannel[]>([]);
const currentChannelName = ref("主聊天室");
const showNewChannel = ref(false);
const newChannelTopic = ref("");
const creatingChannel = ref(false);

const members = ref<ChatMember[]>([]);
const removedSeats = ref<RemovedSeat[]>([]);
const freeDiscussion = ref(false);
const freeDiscussionUsed = ref<number | null>(null);
const freeDiscussionLimit = ref<number | null>(null);
const LIMIT_DEFAULT = 30;
const LIMIT_MIN = 1;
const LIMIT_MAX = 200;
const freeDiscussionLimitDraft = ref(String(LIMIT_DEFAULT));
const editingFreeDiscussionLimit = ref(false);
const savingFreeDiscussionLimit = ref(false);
const limitNotice = ref("");
let limitNoticeTimer: number | null = null;
const togglingFreeDiscussion = ref(false);
const reinvitingSeat = ref("");
const releasingSeat = ref("");
const revealingThreadId = ref("");
const inviteFallback = ref<{ seat: string; prompt: string; label?: string } | null>(null);
const defaultJoinPrompt = ref("");
const joinGuides = ref<JoinGuide[]>([]);
const threads = ref<ChatThread[]>([]);
const messages = ref<ChatMessage[]>([]);
const selectedThreadId = ref<string | null>(null);
const hostSeatOfChannel = ref("");
const savingHostSeat = ref(false);
const clearedBeforeSeq = ref(0);
const archivesTotal = ref(0);
const archiving = ref(false);
const dissolving = ref(false);
const archiveNotice = ref("");
const showArchivesModal = ref(false);
const archivesLoading = ref(false);
const archiveList = ref<ChatArchive[]>([]);
const archiveListTotal = ref(0);
const archiveDetail = ref<(ChatArchive & { messages: ChatMessage[] }) | null>(null);
const archiveDetailLoading = ref(false);
let archivesRequest = 0;
let archiveDetailRequest = 0;

const inputText = ref("");
const supportsFreeChat = ref(false);
const crossReview = ref(true);
const sendMode = ref<"chat" | "qa" | "discuss" | "review" | "blind">("chat");
const hostSeat = ref("");
const targetSeats = ref<string[]>([]);
const targetPath = ref("");
const sending = ref(false);
const errorMsg = ref("");
const showGuides = ref(false);

const SEAT_TAG_GROUPS = [
  { key: "role", label: "职责", tags: ["主要负责人", "执行主力", "辅助执行"] },
  { key: "ability", label: "能力", tags: ["能力顶尖", "能力强", "擅长常规任务"] },
  { key: "quota", label: "额度", tags: ["额度紧张", "额度充足", "额度近乎无限"] },
] as const;

const SEAT_TAG_PRESET_COMBOS = [
  { label: "负责人·顶尖·紧张", tags: ["主要负责人", "能力顶尖", "额度紧张"] },
  { label: "主力·强·充足", tags: ["执行主力", "能力强", "额度充足"] },
  { label: "辅助·常规·近乎无限", tags: ["辅助执行", "擅长常规任务", "额度近乎无限"] },
] as const;

const TAG_TO_GROUP = new Map<string, readonly string[]>(
  SEAT_TAG_GROUPS.flatMap((g) => g.tags.map((t) => [t, g.tags] as const))
);
const ALL_GROUP_TAGS = new Set<string>(SEAT_TAG_GROUPS.flatMap((g) => [...g.tags]));
const MAX_SEAT_TAGS = 6;
const MAX_TAG_LENGTH = 12;

const editingTagMember = ref<{ seat: string; displayName: string } | null>(null);
const tagDraft = ref<string[]>([]);
const customTagInput = ref("");
const savingTags = ref(false);
const tagErrorMsg = ref("");
const localSeatTags = ref<Record<string, string[]>>({});

interface CopyTagCandidate {
  seat: string;
  displayName: string;
  sourceTags: string[];
  targetTags: string[];
  selected: boolean;
}

const showCopyTagsModal = ref(false);
const copySourceChannelId = ref("");
const loadingCopySource = ref(false);
const copyingTags = ref(false);
const copyTagsError = ref("");
const copyCandidates = ref<CopyTagCandidate[]>([]);

const otherChannels = computed(() => channels.value.filter((c) => c.channel_id !== channelId.value));
const selectedCopyCount = computed(() => copyCandidates.value.filter((c) => c.selected).length);

function seatTagCacheKey(cid: string, seat: string): string {
  return `${cid}:${seat.toUpperCase()}`;
}

function normalizeTagList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return raw.map((t) => (typeof t === "string" ? t.trim() : "")).filter(Boolean);
}

function getMemberTags(m: ChatMember): string[] {
  const fromMember = normalizeTagList(m.tags);
  if (fromMember.length) return fromMember;
  if (Array.isArray(m.tags)) return [];
  return localSeatTags.value[seatTagCacheKey(channelId.value, m.seat)] || [];
}

function getGuideTags(g: JoinGuide): string[] {
  const fromGuide = normalizeTagList(g.tags);
  if (fromGuide.length) return fromGuide;
  return localSeatTags.value[seatTagCacheKey(channelId.value, g.seat)] || [];
}

function getCurrentChannelSeatTags(seat: string): string[] {
  const norm = seat.toUpperCase();
  const mem = members.value.find((m) => m.seat.toUpperCase() === norm);
  if (mem) return getMemberTags(mem);
  const guide = joinGuides.value.find((g) => g.seat.toUpperCase() === norm);
  if (guide) return getGuideTags(guide);
  return localSeatTags.value[seatTagCacheKey(channelId.value, norm)] || [];
}

const maxWaitSeconds = ref<number | null>(null);
const workingHeartbeatExpireSeconds = computed(() => {
  const mw = maxWaitSeconds.value;
  if (typeof mw === "number" && Number.isFinite(mw) && mw > 0) {
    return Math.max(120, Math.floor(2.5 * mw));
  }
  return 150;
});

function isWorkingHeartbeatExpired(m: ChatMember): boolean {
  return m.online_status === "WORKING" && m.idle_seconds > workingHeartbeatExpireSeconds.value;
}

function isSeatDispatchable(m: ChatMember): boolean {
  return (m.online_status === "ONLINE" || m.online_status === "WORKING") && !isWorkingHeartbeatExpired(m);
}

const hostDispatchable = computed(() => {
  if (!hostSeatOfChannel.value) return false;
  const hit = members.value.find((m) => m.seat.toUpperCase() === hostSeatOfChannel.value);
  return !!hit && isSeatDispatchable(hit);
});

const hostFlowActive = computed(
  () => hostDispatchable.value && ["qa", "discuss", "review"].includes(sendMode.value)
);

const staleBusySeats = computed(() => {
  const out = new Set<string>();
  for (const th of activeThreads.value) {
    for (const s of th.offline_pending || []) {
      out.add(s.toUpperCase());
    }
  }
  return out;
});

const selectedHostUnreachable = computed(() => {
  if (!hostSeat.value || !["discuss", "review"].includes(sendMode.value)) return false;
  const hit = members.value.find((m) => m.seat === hostSeat.value);
  return !!hit && !isSeatDispatchable(hit);
});

const unreachableTargetSeats = computed(() =>
  targetSeats.value.filter((seat) => {
    const hit = members.value.find((m) => m.seat === seat);
    return !!hit && !isSeatDispatchable(hit);
  })
);

function formatHostOption(m: ChatMember): string {
  const tags = getMemberTags(m);
  const tagTxt = tags.length ? ` [${tags.slice(0, 3).join("/")}]` : "";
  const st = isSeatDispatchable(m)
    ? `${statusLabel[m.online_status] || m.online_status}·${m.idle_seconds}s前`
    : isWorkingHeartbeatExpired(m)
      ? `处理中·心跳超时/暂不可新派单(${m.idle_seconds}s前)`
      : `心跳过期·不可派单(${m.idle_seconds}s前)`;
  return `主持人: ${m.seat} 席 · ${m.display_name}${tagTxt} · ${st}`;
}

function seatTagClass(tag: string): string {
  if (tag === "主要负责人" || tag === "执行主力" || tag === "辅助执行") return "primary";
  if (tag === "能力顶尖" || tag === "能力强" || tag === "擅长常规任务") return "strong";
  if (tag === "额度充足" || tag === "额度近乎无限") return "ok";
  if (tag === "额度紧张") return "warn";
  return "custom";
}

function openTagEditor(target: { seat: string; display_name?: string; tags?: string[] }) {
  editingTagMember.value = { seat: target.seat, displayName: target.display_name || `${target.seat}席` };
  const initialTags = getCurrentChannelSeatTags(target.seat);
  tagDraft.value = [...initialTags].slice(0, MAX_SEAT_TAGS);
  customTagInput.value = "";
  tagErrorMsg.value = "";
}

function closeTagEditor() {
  if (savingTags.value) return;
  editingTagMember.value = null;
  tagErrorMsg.value = "";
}

function togglePresetTag(tag: string) {
  tagErrorMsg.value = "";
  const idx = tagDraft.value.indexOf(tag);
  if (idx >= 0) {
    tagDraft.value.splice(idx, 1);
    return;
  }
  const groupTags = TAG_TO_GROUP.get(tag);
  const next = groupTags ? tagDraft.value.filter((t) => !groupTags.includes(t)) : [...tagDraft.value];
  if (next.length >= MAX_SEAT_TAGS) {
    tagErrorMsg.value = `最多可设置 ${MAX_SEAT_TAGS} 个标签`;
    return;
  }
  next.push(tag);
  tagDraft.value = next;
}

function applyTagCombo(comboTags: readonly string[]) {
  tagErrorMsg.value = "";
  // 替换三组预设标签，同时保留所有自定义标签
  const customTags = tagDraft.value.filter((t) => !ALL_GROUP_TAGS.has(t));
  const next = [...comboTags, ...customTags];
  if (next.length > MAX_SEAT_TAGS) {
    tagErrorMsg.value = `套用后超过 ${MAX_SEAT_TAGS} 个上限，请先精简自定义标签`;
    return;
  }
  tagDraft.value = next;
}

function addCustomTag() {
  tagErrorMsg.value = "";
  const cleaned = customTagInput.value.trim();
  if (!cleaned) return;
  if (Array.from(cleaned).length > MAX_TAG_LENGTH) {
    tagErrorMsg.value = `单个标签最多 ${MAX_TAG_LENGTH} 个字符`;
    return;
  }
  if (tagDraft.value.includes(cleaned)) {
    customTagInput.value = "";
    return;
  }
  const groupTags = TAG_TO_GROUP.get(cleaned);
  const next = groupTags ? tagDraft.value.filter((t) => !groupTags.includes(t)) : [...tagDraft.value];
  if (next.length >= MAX_SEAT_TAGS) {
    tagErrorMsg.value = `最多可设置 ${MAX_SEAT_TAGS} 个标签`;
    return;
  }
  next.push(cleaned);
  tagDraft.value = next;
  customTagInput.value = "";
}

function onCustomTagKeydown(e: KeyboardEvent) {
  if (e.isComposing) return;
  if (e.key === "Enter") {
    e.preventDefault();
    addCustomTag();
  }
}

function removeDraftTag(tag: string) {
  tagErrorMsg.value = "";
  tagDraft.value = tagDraft.value.filter((t) => t !== tag);
}

function clearDraftTags() {
  tagErrorMsg.value = "";
  tagDraft.value = [];
}

async function saveSeatTags() {
  if (!editingTagMember.value || savingTags.value) return;
  savingTags.value = true;
  tagErrorMsg.value = "";
  const seat = editingTagMember.value.seat;
  try {
    const res = await props.api<{ tags?: string[] }>(
      `/api/v1/chat/channels/${encodeURIComponent(channelId.value)}/seats/${encodeURIComponent(seat)}/tags`,
      {
        method: "PUT",
        body: JSON.stringify({ tags: tagDraft.value }),
      }
    );
    const saved = Array.isArray(res?.tags) ? normalizeTagList(res.tags) : [...tagDraft.value];
    localSeatTags.value[seatTagCacheKey(channelId.value, seat)] = saved;
    editingTagMember.value = null;
    await loadState(false);
  } catch (e: any) {
    tagErrorMsg.value = e.message || "保存标签失败";
  } finally {
    savingTags.value = false;
  }
}

async function loadCopySourceTags(srcCid: string) {
  if (!srcCid) {
    copyCandidates.value = [];
    return;
  }
  loadingCopySource.value = true;
  copyTagsError.value = "";
  try {
    const data = await props.api<{
      members?: ChatMember[];
      join_guides?: JoinGuide[];
      seat_tags?: Record<string, string[]>;
    }>(`/api/v1/chat/channels/${encodeURIComponent(srcCid)}/state?after_seq=-1&limit=1`);
    const bySeat = new Map<string, { displayName: string; tags: string[] }>();
    for (const m of data.members || []) {
      const tags = normalizeTagList(m.tags);
      if (tags.length) {
        bySeat.set(m.seat.toUpperCase(), { displayName: m.display_name || `${m.seat}席`, tags });
      }
    }
    for (const g of data.join_guides || []) {
      const seat = g.seat.toUpperCase();
      const tags = normalizeTagList(g.tags);
      if (tags.length && !bySeat.has(seat)) {
        bySeat.set(seat, { displayName: g.display_name || `${seat}席`, tags });
      }
    }
    if (data.seat_tags && typeof data.seat_tags === "object") {
      for (const [seat, raw] of Object.entries(data.seat_tags)) {
        const norm = seat.toUpperCase();
        const tags = normalizeTagList(raw);
        if (tags.length && !bySeat.has(norm)) {
          bySeat.set(norm, { displayName: `${norm}席`, tags });
        }
      }
    }
    copyCandidates.value = Array.from(bySeat.entries())
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([seat, info]) => {
        const targetTags = getCurrentChannelSeatTags(seat);
        return {
          seat,
          displayName: info.displayName,
          sourceTags: info.tags,
          targetTags,
          // 目标频道已有标签时默认不勾选，避免静默覆盖
          selected: targetTags.length === 0,
        };
      });
  } catch (e: any) {
    copyCandidates.value = [];
    copyTagsError.value = e.message || "读取来源频道标签失败";
  } finally {
    loadingCopySource.value = false;
  }
}

async function openCopyTagsModal() {
  if (!otherChannels.value.length) return;
  showCopyTagsModal.value = true;
  copyTagsError.value = "";
  const preferred = otherChannels.value.find((c) => c.channel_id === "lobby") || otherChannels.value[0];
  copySourceChannelId.value = preferred.channel_id;
  await loadCopySourceTags(preferred.channel_id);
}

function closeCopyTagsModal() {
  if (copyingTags.value) return;
  showCopyTagsModal.value = false;
  copyTagsError.value = "";
}

async function executeCopyTags() {
  const chosen = copyCandidates.value.filter((c) => c.selected);
  if (!chosen.length || copyingTags.value) return;
  copyingTags.value = true;
  copyTagsError.value = "";
  try {
    for (const item of chosen) {
      const res = await props.api<{ tags?: string[] }>(
        `/api/v1/chat/channels/${encodeURIComponent(channelId.value)}/seats/${encodeURIComponent(item.seat)}/tags`,
        {
          method: "PUT",
          body: JSON.stringify({ tags: item.sourceTags }),
        }
      );
      localSeatTags.value[seatTagCacheKey(channelId.value, item.seat)] = Array.isArray(res?.tags)
        ? normalizeTagList(res.tags)
        : [...item.sourceTags];
    }
    showCopyTagsModal.value = false;
    await loadState(false);
  } catch (e: any) {
    copyTagsError.value = e.message || "复制标签失败";
  } finally {
    copyingTags.value = false;
  }
}

function onWindowKeydown(e: KeyboardEvent) {
  if (e.key === "Escape") {
    if (editingTagMember.value && !savingTags.value) {
      closeTagEditor();
    } else if (showCopyTagsModal.value && !copyingTags.value) {
      closeCopyTagsModal();
    } else if (showArchivesModal.value) {
      showArchivesModal.value = false;
    }
  }
}
const listEl = ref<HTMLElement | null>(null);
const inputEl = ref<HTMLTextAreaElement | null>(null);
const nowTs = ref(Date.now());
let pollTimer: number | null = null;

const activeThreads = computed(() => threads.value.filter((t) => t.status === "ACTIVE"));
const visibleMessages = computed(() => {
  if (!selectedThreadId.value) return messages.value;
  return messages.value.filter((m) => m.thread_id === selectedThreadId.value);
});

const onlineCount = computed(
  () => members.value.filter((m) => m.online_status === "ONLINE" || m.online_status === "WORKING").length
);

const missingGuides = computed(() => {
  const joinedSeats = new Set(members.value.map((m) => m.seat.toUpperCase()));
  return joinGuides.value.filter((g) => !joinedSeats.has(g.seat.toUpperCase()) && !g.removed);
});

const displayedGuides = computed(() => {
  return showGuides.value ? joinGuides.value : missingGuides.value;
});

const freeDiscussionQuotaLabel = computed(() => {
  const limit = freeDiscussionLimit.value;
  if (limit === null) return "";
  const used = freeDiscussionUsed.value ?? 0;
  return used >= limit ? `已达上限 ${used}/${limit}` : `本轮 AI 互见 ${used}/${limit}`;
});

const headerTitle = computed(() => {
  if (selectedThreadId.value) return "任务线程对话（追问模式）";
  const cid = channelId.value;
  const cname = currentChannelName.value || (cid === "lobby" ? "主聊天室" : `聊天室 ${cid}`);
  if (/^\d+$/.test(cid) && cname !== `聊天室 ${cid}`) {
    return `#${cid} · ${cname}`;
  }
  return `${cname} · 持续心跳待命`;
});

const statusLabel: Record<string, string> = {
  ONLINE: "在线待命",
  WORKING: "处理任务中",
  STALE: "心跳超时",
  OFFLINE: "离线",
};

const kindLabel: Record<string, string> = {
  DELEGATE: "席位委派",
  QA: "单轮问答",
  DISCUSS: "方案讨论",
  REVIEW: "独立审查",
  BLIND: "盲交揭晓",
};

const phaseLabel: Record<string, string> = {
  QA: "等待回复",
  INDEPENDENT: "独立提交中",
  DISCUSSION: "交叉讨论中",
  SYNTHESIZING: "主持人分配/汇总中",
  DONE: "已完成",
};

const selectedThread = computed(() =>
  selectedThreadId.value ? threads.value.find((t) => t.thread_id === selectedThreadId.value) ?? null : null
);

const delegateSummaryFallback = computed(() => {
  const th = selectedThread.value;
  if (!th || th.kind !== "DELEGATE" || th.status !== "DONE") return "";
  const summary = typeof th.summary_md === "string" ? th.summary_md.trim() : "";
  if (!summary) return "";
  // 仅当可见消息里没有与当前摘要匹配的 RESULT/CONCLUSION 时，补展当前轮摘要。
  const hasMatchingCurrent = visibleMessages.value.some(
    (m) => (m.msg_type === "RESULT" || m.msg_type === "CONCLUSION") && (m.content || "").trim() === summary
  );
  return hasMatchingCurrent ? "" : summary;
});

const delegateStateLabel: Record<string, string> = {
  PENDING: "待领",
  DELIVERED: "处理中",
  WORKING: "处理中",
  SUBMITTED: "已完成",
  DONE: "已完成",
  CANCELLED: "已取消",
};

function getDelegateStatus(th: ChatThread): { label: string; cls: string } {
  if (th.status === "CANCELLED") return { label: "已取消", cls: "" };
  if (th.status === "DONE") return { label: "已完成", cls: "ok" };
  const tasks = Array.isArray(th.tasks) ? th.tasks : [];
  const states = tasks.map((t) => (t?.state || "").toUpperCase()).filter(Boolean);
  if (states.some((s) => s === "DELIVERED" || s === "WORKING")) {
    return { label: "处理中", cls: "warn" };
  }
  if (states.some((s) => s === "PENDING")) {
    return { label: "待领", cls: "warn" };
  }
  if (states.length && states.every((s) => s === "SUBMITTED" || s === "DONE")) {
    return { label: "已完成", cls: "ok" };
  }
  if (states.length && states.every((s) => s === "CANCELLED")) {
    return { label: "已取消", cls: "" };
  }
  return { label: "待领", cls: "warn" };
}

function getDelegateTaskSummary(th: ChatThread): string {
  const tasks = Array.isArray(th.tasks) ? th.tasks : [];
  if (!tasks.length) return "";
  return tasks
    .filter((t) => t?.assignee_seat)
    .map((t) => {
      const label = delegateStateLabel[(t.state || "").toUpperCase()];
      return label ? `${t.assignee_seat}:${label}` : t.assignee_seat;
    })
    .join(" / ");
}

function getThreadBadge(th: ChatThread): { text: string; cls: string } {
  if (th.kind === "DELEGATE") {
    const st = getDelegateStatus(th);
    return { text: `${kindLabel.DELEGATE} · ${st.label}`, cls: st.cls };
  }
  const stText =
    th.status === "ACTIVE"
      ? phaseLabel[th.phase] || th.phase
      : th.status === "DONE"
        ? "已完成"
        : "已结束";
  return {
    text: `${kindLabel[th.kind] || th.kind} · ${stText}`,
    cls: th.status === "ACTIVE" ? "warn" : th.status === "DONE" ? "ok" : "",
  };
}

function formatDelegateRoute(th: ChatThread): string {
  const from = th.host_seat || "未指定";
  const participants = Array.isArray(th.participants) ? th.participants.filter(Boolean) : [];
  const to = participants.length ? participants.join("/") : "未指定";
  return `${from} → ${to}`;
}

function formatDelegateElapsed(th: ChatThread): string {
  if (!th.created_at) return "";
  const start = new Date(th.created_at).getTime();
  if (Number.isNaN(start)) return "";
  const end = th.closed_at
    ? new Date(th.closed_at).getTime()
    : th.status === "ACTIVE"
      ? nowTs.value
      : NaN;
  if (Number.isNaN(end)) return "";
  const totalSec = Math.max(0, Math.floor((end - start) / 1000));
  const duration =
    totalSec < 60
      ? `${totalSec}s`
      : totalSec < 3600
        ? `${Math.floor(totalSec / 60)}m${totalSec % 60}s`
        : `${Math.floor(totalSec / 3600)}h${Math.floor((totalSec % 3600) / 60)}m`;
  const isMultiRound = typeof th.round_num === "number" && th.round_num > 1;
  if (isMultiRound) return `第 ${th.round_num} 轮 · 线程总耗时 ${duration}`;
  return th.status === "ACTIVE" ? `已耗时 ${duration}` : `耗时 ${duration}`;
}

function getDelegateResultAction(th: ChatThread): string {
  if (th.kind !== "DELEGATE") return "";
  const hasMsgResult = messages.value.some(
    (m) => m.thread_id === th.thread_id && (m.msg_type === "RESULT" || m.msg_type === "CONCLUSION")
  );
  if (th.status === "DONE") {
    const hasSummary = typeof th.summary_md === "string" && !!th.summary_md.trim();
    return hasSummary || hasMsgResult ? "查看结果" : "";
  }
  // 进行中或已取消时不把历史轮次结果标为本轮结果，仅在确有旧 RESULT 时提供历史入口。
  return hasMsgResult ? "历史结果" : "";
}

function openThread(tid: string) {
  selectedThreadId.value = tid;
  scrollToBottom();
}

function formatTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function formatDateTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

async function setChannelHost(seat: string) {
  if (savingHostSeat.value) return;
  const channel = channelId.value;
  savingHostSeat.value = true;
  errorMsg.value = "";
  try {
    const res = await props.api<{ host_seat?: string }>(
      `/api/v1/chat/channels/${encodeURIComponent(channel)}/host`,
      { method: "PUT", body: JSON.stringify({ seat }) }
    );
    if (channel !== channelId.value) return;
    hostSeatOfChannel.value = (res?.host_seat || "").toUpperCase();
    await loadState(false);
  } catch (e: any) {
    if (channel === channelId.value) errorMsg.value = e.message || "设置主持人失败";
  } finally {
    if (channel === channelId.value) savingHostSeat.value = false;
  }
}

function confirmArchiveClear() {
  const cname = currentChannelName.value || (channelId.value === "lobby" ? "主聊天室" : `聊天室 ${channelId.value}`);
  props.askConfirm(
    `确认归档并清屏「${cname}」？`,
    "将把当前聊天室已有消息归档保存并清空界面显示；在线席位、心跳与进行中任务不受影响，归档内容可在「归档记录」中查看。",
    archiveAndClear
  );
}

async function archiveAndClear() {
  if (archiving.value) return;
  const channel = channelId.value;
  archiving.value = true;
  errorMsg.value = "";
  try {
    const res = await props.api<{ archived?: number; cleared_before_seq?: number }>(
      `/api/v1/chat/channels/${encodeURIComponent(channel)}/archive`,
      { method: "POST" }
    );
    if (channel !== channelId.value) return;
    const n = typeof res?.archived === "number" ? res.archived : 0;
    archiveNotice.value = n > 0 ? `已归档 ${n} 条消息并清屏` : "当前没有可归档的新消息";
    await loadState(true);
  } catch (e: any) {
    if (channel === channelId.value) errorMsg.value = e.message || "归档清屏失败";
  } finally {
    if (channel === channelId.value) archiving.value = false;
  }
}

async function dissolveChannel() {
  if (dissolving.value) return;
  const channel = channelId.value;
  dissolving.value = true;
  errorMsg.value = "";
  try {
    const res = await props.api<{ notified?: string[] }>(
      `/api/v1/chat/channels/${encodeURIComponent(channel)}/dissolve`,
      { method: "POST", body: JSON.stringify({}) }
    );
    if (channel !== channelId.value) return;
    const notified = Array.isArray(res?.notified) ? res.notified : [];
    showLimitNotice(
      notified.length ? `已发送解散通知，提醒 ${notified.join("、")} 席下线` : "已发送解散通知"
    );
    await loadState(true);
  } catch (e: any) {
    if (channel === channelId.value) errorMsg.value = e.message || "发送解散通知失败";
  } finally {
    if (channel === channelId.value) dissolving.value = false;
  }
}

async function loadArchives(append = false) {
  const channel = channelId.value;
  const request = ++archivesRequest;
  const offset = append ? archiveList.value.length : 0;
  archivesLoading.value = true;
  try {
    const res = await props.api<{ archives?: ChatArchive[]; total?: number }>(
      `/api/v1/chat/channels/${encodeURIComponent(channel)}/archives?limit=20&offset=${offset}`
    );
    if (request !== archivesRequest || channel !== channelId.value) return;
    const page = Array.isArray(res?.archives) ? res.archives : [];
    archiveList.value = append ? [...archiveList.value, ...page] : page;
    archiveListTotal.value =
      typeof res?.total === "number" && Number.isFinite(res.total) && res.total >= 0
        ? Math.floor(res.total)
        : archiveList.value.length;
  } catch (e: any) {
    if (request === archivesRequest && channel === channelId.value) {
      errorMsg.value = e.message || "加载归档记录失败";
    }
  } finally {
    if (request === archivesRequest) archivesLoading.value = false;
  }
}

async function openArchiveDetail(archiveId: string) {
  const channel = channelId.value;
  const request = ++archiveDetailRequest;
  archiveDetailLoading.value = true;
  try {
    const res = await props.api<{ archive?: ChatArchive & { messages: ChatMessage[] } }>(
      `/api/v1/chat/archives/${encodeURIComponent(archiveId)}`
    );
    if (request !== archiveDetailRequest || channel !== channelId.value) return;
    if (res?.archive && res.archive.archive_id === archiveId) {
      archiveDetail.value = {
        ...res.archive,
        messages: Array.isArray(res.archive.messages) ? res.archive.messages : [],
      };
    }
  } catch (e: any) {
    if (request === archiveDetailRequest && channel === channelId.value) {
      errorMsg.value = e.message || "加载归档内容失败";
    }
  } finally {
    if (request === archiveDetailRequest) archiveDetailLoading.value = false;
  }
}

async function openArchivesModal() {
  const channel = channelId.value;
  showArchivesModal.value = true;
  archiveDetail.value = null;
  archiveList.value = [];
  archiveListTotal.value = 0;
  archiveDetailRequest += 1;
  await loadArchives(false);
  if (channel !== channelId.value || !showArchivesModal.value) return;
  if (archiveList.value.length) {
    await openArchiveDetail(archiveList.value[0].archive_id);
  }
}

function toggleTargetSeat(seat: string) {
  const idx = targetSeats.value.indexOf(seat);
  if (idx >= 0) {
    targetSeats.value.splice(idx, 1);
  } else {
    targetSeats.value.push(seat);
  }
}

function renderMd(txt: string): string {
  return renderSafeMarkdown(txt);
}

function fillExample(mode: "chat" | "qa" | "discuss" | "review" | "blind", text: string) {
  sendMode.value = mode;
  inputText.value = text;
}

async function scrollToBottom() {
  await nextTick();
  if (listEl.value) {
    listEl.value.scrollTop = listEl.value.scrollHeight;
  }
}

async function loadChannels() {
  try {
    const res = await props.api<{ channels: ChatChannel[] }>("/api/v1/chat/channels");
    channels.value = res.channels;
    const hit = res.channels.find((c) => c.channel_id === channelId.value);
    if (hit) {
      currentChannelName.value = hit.name;
    } else if (res.channels.length) {
      channelId.value = res.channels[0].channel_id;
      currentChannelName.value = res.channels[0].name;
    }
  } catch {
    // ignore channel list fetch errors
  }
}

async function selectChannel(cid: string) {
  if (channelId.value === cid && !selectedThreadId.value) return;
  channelId.value = cid;
  sendMode.value = "chat";
  selectedThreadId.value = null;
  targetSeats.value = [];
  hostSeat.value = "";
  removedSeats.value = [];
  freeDiscussion.value = false;
  freeDiscussionUsed.value = null;
  freeDiscussionLimit.value = null;
  freeDiscussionLimitDraft.value = String(LIMIT_DEFAULT);
  editingFreeDiscussionLimit.value = false;
  savingFreeDiscussionLimit.value = false;
  limitNotice.value = "";
  if (limitNoticeTimer) {
    window.clearTimeout(limitNoticeTimer);
    limitNoticeTimer = null;
  }
  togglingFreeDiscussion.value = false;
  reinvitingSeat.value = "";
  releasingSeat.value = "";
  revealingThreadId.value = "";
  inviteFallback.value = null;
  editingTagMember.value = null;
  showCopyTagsModal.value = false;
  hostSeatOfChannel.value = "";
  savingHostSeat.value = false;
  clearedBeforeSeq.value = 0;
  archivesTotal.value = 0;
  archiving.value = false;
  dissolving.value = false;
  archiveNotice.value = "";
  showArchivesModal.value = false;
  archivesLoading.value = false;
  archiveList.value = [];
  archiveListTotal.value = 0;
  archiveDetail.value = null;
  archiveDetailLoading.value = false;
  archivesRequest += 1;
  archiveDetailRequest += 1;
  errorMsg.value = "";
  const url = new URL(window.location.href);
  url.searchParams.set("channel", cid);
  window.history.replaceState({}, "", url.toString());
  const hit = channels.value.find((c) => c.channel_id === cid);
  if (hit) currentChannelName.value = hit.name;
  await loadState(true);
}

async function createChannel() {
  if (creatingChannel.value) return;
  creatingChannel.value = true;
  errorMsg.value = "";
  try {
    const res = await props.api<{ channel: ChatChannel }>("/api/v1/chat/channels", {
      method: "POST",
      body: JSON.stringify({ topic: newChannelTopic.value.trim() }),
    });
    newChannelTopic.value = "";
    showNewChannel.value = false;
    await loadChannels();
    await selectChannel(res.channel.channel_id);
  } catch (e: any) {
    errorMsg.value = e.message || "创建聊天室失败";
  } finally {
    creatingChannel.value = false;
  }
}

function confirmDeleteChannel(ch: ChatChannel) {
  props.askConfirm(
    `确认删除「${ch.name}」？`,
    `将清除编号 ${ch.channel_id} 聊天室内的全部消息、任务与当前会话记录。`,
    async () => {
      await props.api(`/api/v1/chat/channels/${encodeURIComponent(ch.channel_id)}`, { method: "DELETE" });
      await loadChannels();
      if (channelId.value === ch.channel_id) {
        await selectChannel("lobby");
      }
    }
  );
}

const followupBlocked = computed(() => !!selectedThreadId.value &&
  threads.value.find((th) => th.thread_id === selectedThreadId.value)?.status !== "DONE");

let stateRequest = 0;
async function loadState(autoScroll = false) {
  const request = ++stateRequest;
  const channel = channelId.value;
  try {
    const prevSeq = messages.value[messages.value.length - 1]?.seq ?? 0;
    const data = await props.api<{
      supports_free_chat?: boolean;
      free_discussion?: boolean;
      free_discussion_used?: number;
      free_discussion_limit?: number;
      cleared_before_seq?: number;
      archives?: ChatArchive[];
      archives_total?: number;
      channel: { channel_id: string; name: string; host_seat?: string };
      config?: { max_wait_seconds?: number };
      members: ChatMember[];
      removed_seats?: RemovedSeat[];
      default_join_prompt?: string;
      join_guides: JoinGuide[];
      seat_tags?: Record<string, string[]>;
      threads: ChatThread[];
      messages: ChatMessage[];
    }>(`/api/v1/chat/channels/${encodeURIComponent(channel)}/state?after_seq=-1&limit=250`);
    if (request !== stateRequest || channel !== channelId.value) return;
    if (data.channel?.name) {
      currentChannelName.value = data.channel.name;
    }
    hostSeatOfChannel.value = (data.channel?.host_seat || "").toUpperCase();
    clearedBeforeSeq.value =
      typeof data.cleared_before_seq === "number" && Number.isFinite(data.cleared_before_seq)
        ? Math.max(0, Math.floor(data.cleared_before_seq))
        : 0;
    const archivesTotalRaw = data.archives_total;
    archivesTotal.value =
      typeof archivesTotalRaw === "number" && Number.isFinite(archivesTotalRaw) && archivesTotalRaw >= 0
        ? Math.floor(archivesTotalRaw)
        : Array.isArray(data.archives)
          ? data.archives.length
          : 0;
    const mw = data.config?.max_wait_seconds;
    maxWaitSeconds.value = typeof mw === "number" && Number.isFinite(mw) && mw > 0 ? mw : null;
    supportsFreeChat.value = data.supports_free_chat === true;
    freeDiscussion.value = data.free_discussion === true;
    const limitBeforeSync = freeDiscussionLimit.value ?? LIMIT_DEFAULT;
    const shouldSyncLimitDraft =
      !editingFreeDiscussionLimit.value && freeDiscussionLimitDraft.value.trim() === String(limitBeforeSync);
    const fdUsedRaw = data.free_discussion_used;
    if (typeof fdUsedRaw === "number" && Number.isFinite(fdUsedRaw) && fdUsedRaw >= 0) {
      freeDiscussionUsed.value = Math.floor(fdUsedRaw);
    }
    const fdLimitRaw = data.free_discussion_limit;
    if (typeof fdLimitRaw === "number" && Number.isFinite(fdLimitRaw) && fdLimitRaw > 0) {
      freeDiscussionLimit.value = Math.floor(fdLimitRaw);
    }
    if (shouldSyncLimitDraft) {
      freeDiscussionLimitDraft.value = String(freeDiscussionLimit.value ?? LIMIT_DEFAULT);
    }
    members.value = data.members;
    removedSeats.value = Array.isArray(data.removed_seats) ? data.removed_seats : [];
    defaultJoinPrompt.value = data.default_join_prompt || "";
    joinGuides.value = data.join_guides;
    if (data.seat_tags && typeof data.seat_tags === "object") {
      const prefix = `${channel}:`;
      for (const key of Object.keys(localSeatTags.value)) {
        if (key.startsWith(prefix)) {
          delete localSeatTags.value[key];
        }
      }
      for (const [seat, raw] of Object.entries(data.seat_tags)) {
        localSeatTags.value[seatTagCacheKey(channel, seat)] = normalizeTagList(raw);
      }
    }
    for (const m of data.members) {
      if (Array.isArray(m.tags)) {
        localSeatTags.value[seatTagCacheKey(channel, m.seat)] = normalizeTagList(m.tags);
      }
    }
    threads.value = data.threads;
    messages.value = data.messages;
    nowTs.value = Date.now();
    if (autoScroll || (data.messages[data.messages.length - 1]?.seq ?? 0) > prevSeq) {
      await scrollToBottom();
    }
  } catch (e: any) {
    if (request === stateRequest && channel === channelId.value) {
      errorMsg.value = e.message || "加载聊天室状态失败";
    }
  }
}

async function sendMessage() {
  const txt = inputText.value.trim();
  if (!txt || sending.value || followupBlocked.value) return;
  if (selectedHostUnreachable.value) {
    errorMsg.value = `所选主持人 ${hostSeat.value} 席心跳过期不可派单，请改选在线席位或切换为自动。`;
    return;
  }
  if (unreachableTargetSeats.value.length) {
    errorMsg.value = `所选目标席位 ${unreachableTargetSeats.value.join("、")} 心跳超时暂不可派单，请取消勾选或等待重连。`;
    return;
  }
  if (!selectedThreadId.value && !supportsFreeChat.value && sendMode.value !== "qa") {
    errorMsg.value = "当前后端尚未支持自由聊天和新派单规则，请重启 AI Meeting 服务后刷新。";
    return;
  }
  errorMsg.value = "";
  sending.value = true;
  try {
    if (selectedThreadId.value) {
      await props.api(`/api/v1/chat/threads/${encodeURIComponent(selectedThreadId.value)}/followup`, {
        method: "POST",
        body: JSON.stringify({
          text: txt,
          target_seats: targetSeats.value.length ? targetSeats.value : null,
        }),
      });
    } else {
      await props.api(`/api/v1/chat/channels/${encodeURIComponent(channelId.value)}/send`, {
        method: "POST",
        body: JSON.stringify({
          text: txt,
          mode: sendMode.value,
          cross_review: crossReview.value,
          host_seat: ["review", "discuss"].includes(sendMode.value) ? hostSeat.value || null : null,
          target_seats: targetSeats.value.length ? targetSeats.value : null,
          target_path: targetPath.value.trim(),
        }),
      });
    }
    inputText.value = "";
    sendMode.value = "chat";
    targetSeats.value = [];
    hostSeat.value = "";
    targetPath.value = "";
    await loadState(true);
  } catch (e: any) {
    errorMsg.value = e.message || "发送失败";
  } finally {
    sending.value = false;
  }
}

async function cancelThread(tid: string) {
  try {
    await props.api(`/api/v1/chat/threads/${encodeURIComponent(tid)}/cancel`, { method: "POST" });
    await loadState(false);
  } catch (e: any) {
    errorMsg.value = e.message || "结束任务失败";
  }
}

function confirmRevealBlind(th: ChatThread) {
  props.askConfirm(
    "确认提前揭晓？",
    "将立即公开已提交的密封内容，并结束未提交席位的盲交任务。",
    () => revealBlindThread(th.thread_id)
  );
}

async function revealBlindThread(tid: string) {
  if (revealingThreadId.value) return;
  const channel = channelId.value;
  revealingThreadId.value = tid;
  errorMsg.value = "";
  try {
    await props.api(`/api/v1/chat/threads/${encodeURIComponent(tid)}/reveal`, { method: "POST" });
    if (channel !== channelId.value) return;
    await loadState(false);
  } catch (e: any) {
    if (channel === channelId.value) errorMsg.value = e.message || "提前揭晓失败";
  } finally {
    if (channel === channelId.value) revealingThreadId.value = "";
  }
}

function confirmRemoveMember(m: ChatMember) {
  props.askConfirm(
    `确认移除 ${m.seat} 席（${m.display_name}）？`,
    `移除后，${m.display_name} 的当前会话将失效，${m.seat} 席将锁定。可在左侧「已移除席位」点击「重新邀请」，复制一次性上线指令。`,
    () => removeMember(m.member_id)
  );
}

async function removeMember(mid: string) {
  try {
    await props.api(`/api/v1/chat/members/${encodeURIComponent(mid)}`, { method: "DELETE" });
    await loadState(false);
  } catch (e: any) {
    errorMsg.value = e.message || "移除席位失败";
  }
}

async function toggleFreeDiscussion() {
  if (togglingFreeDiscussion.value) return;
  const channel = channelId.value;
  const next = !freeDiscussion.value;
  // 先乐观切换以同步复选框状态，失败时回滚
  freeDiscussion.value = next;
  togglingFreeDiscussion.value = true;
  errorMsg.value = "";
  try {
    const res = await props.api<{ free_discussion?: boolean }>(
      `/api/v1/chat/channels/${encodeURIComponent(channel)}/free-discussion`,
      { method: "PUT", body: JSON.stringify({ enabled: next }) }
    );
    if (channel !== channelId.value) return;
    freeDiscussion.value = typeof res?.free_discussion === "boolean" ? res.free_discussion : next;
    await loadState(false);
  } catch (e: any) {
    if (channel !== channelId.value) return;
    freeDiscussion.value = !next;
    errorMsg.value = e.message || "切换自由讨论失败";
  } finally {
    if (channel === channelId.value) togglingFreeDiscussion.value = false;
  }
}

function showLimitNotice(msg: string) {
  limitNotice.value = msg;
  if (limitNoticeTimer) window.clearTimeout(limitNoticeTimer);
  limitNoticeTimer = window.setTimeout(() => {
    limitNotice.value = "";
    limitNoticeTimer = null;
  }, 2500);
}

async function saveFreeDiscussionLimit() {
  if (savingFreeDiscussionLimit.value) return;
  const raw = freeDiscussionLimitDraft.value.trim();
  if (!/^\d+$/.test(raw)) {
    errorMsg.value = `广播上限需为 ${LIMIT_MIN}~${LIMIT_MAX} 的整数。`;
    return;
  }
  const num = Number(raw);
  if (!Number.isInteger(num) || num < LIMIT_MIN || num > LIMIT_MAX) {
    errorMsg.value = `广播上限需为 ${LIMIT_MIN}~${LIMIT_MAX} 的整数。`;
    return;
  }
  const channel = channelId.value;
  savingFreeDiscussionLimit.value = true;
  errorMsg.value = "";
  try {
    const res = await props.api<{ free_discussion_limit?: number }>(
      `/api/v1/chat/channels/${encodeURIComponent(channel)}/free-discussion`,
      { method: "PUT", body: JSON.stringify({ limit: num }) }
    );
    if (channel !== channelId.value) return;
    const saved =
      typeof res?.free_discussion_limit === "number" && Number.isFinite(res.free_discussion_limit)
        ? Math.floor(res.free_discussion_limit)
        : num;
    freeDiscussionLimit.value = saved;
    freeDiscussionLimitDraft.value = String(saved);
    showLimitNotice(`已保存广播上限：${saved} 条`);
    await loadState(false);
  } catch (e: any) {
    if (channel === channelId.value) errorMsg.value = e.message || "保存广播上限失败";
  } finally {
    if (channel === channelId.value) savingFreeDiscussionLimit.value = false;
  }
}

async function reinviteSeat(seat: string) {
  if (reinvitingSeat.value) return;
  const channel = channelId.value;
  reinvitingSeat.value = seat;
  errorMsg.value = "";
  try {
    const res = await props.api<{ join_prompt?: string; status?: "REMOVED" | "PROTECTED" }>(
      `/api/v1/chat/channels/${encodeURIComponent(channel)}/seats/${encodeURIComponent(seat)}/reinvite`,
      { method: "POST" }
    );
    if (channel !== channelId.value) return;
    await loadState(false);
    if (channel !== channelId.value) return;
    if (!res?.join_prompt) {
      errorMsg.value = "重新邀请成功但未返回上线指令，请刷新后再试。";
      return;
    }
    const label = res.status === "PROTECTED" ? `${seat} 席换席邀请指令` : `${seat} 席重新邀请指令`;
    if (channel !== channelId.value) return;
    // 始终弹出指令展示层，确保有明确的复制入口（自动复制仅作辅助）
    inviteFallback.value = { seat, prompt: res.join_prompt, label };
    try {
      await props.copyText(res.join_prompt, label, false);
    } catch {
      // 自动复制失败不影响弹层内手动复制
    }
  } catch (e: any) {
    if (channel === channelId.value) errorMsg.value = e.message || "重新邀请失败";
  } finally {
    if (channel === channelId.value) reinvitingSeat.value = "";
  }
}

async function releaseSeat(seat: string) {
  if (releasingSeat.value) return;
  const channel = channelId.value;
  releasingSeat.value = seat;
  errorMsg.value = "";
  try {
    await props.api(
      `/api/v1/chat/channels/${encodeURIComponent(channel)}/seats/${encodeURIComponent(seat)}/release`,
      { method: "POST" }
    );
    if (channel !== channelId.value) return;
    await loadState(false);
  } catch (e: any) {
    if (channel === channelId.value) errorMsg.value = e.message || "永久移除席位失败";
  } finally {
    if (channel === channelId.value) releasingSeat.value = "";
  }
}

async function retryCopyInvitePrompt() {
  const fb = inviteFallback.value;
  if (!fb) return;
  try {
    await props.copyText(fb.prompt, fb.label || `${fb.seat} 席重新邀请指令`, true);
    inviteFallback.value = null;
  } catch {
    // 仍失败则保留弹层，用户可手动选中复制
  }
}

function onNewChannelKeydown(e: KeyboardEvent) {
  if (e.isComposing) return;
  if (e.key === "Enter" && e.altKey) {
    e.preventDefault();
    createChannel();
  }
}

function syncInputHeight() {
  const el = inputEl.value;
  if (!el) return;
  if (!inputText.value) {
    el.style.height = "";
    el.style.overflowY = "hidden";
    return;
  }
  el.style.height = "auto";
  const maxH = parseFloat(window.getComputedStyle(el).maxHeight) || 200;
  const nextH = Math.min(el.scrollHeight, maxH);
  el.style.height = `${nextH}px`;
  el.style.overflowY = el.scrollHeight > maxH ? "auto" : "hidden";
}

function onInputKeydown(e: KeyboardEvent) {
  if (e.isComposing) return;
  if (e.key === "Enter" && e.altKey) {
    e.preventDefault();
    sendMessage();
  }
}

watch(inputText, () => {
  nextTick(syncInputHeight);
});

watch(
  () => props.refreshTick,
  () => {
    loadChannels();
    loadState(false);
  }
);

onMounted(async () => {
  window.addEventListener("resize", syncInputHeight);
  window.addEventListener("keydown", onWindowKeydown);
  nextTick(syncInputHeight);
  await loadChannels();
  await loadState(true);
  // 定时刷新成员心跳秒数与进行中委派耗时（即使没有新消息也能及时更新）
  pollTimer = window.setInterval(() => {
    nowTs.value = Date.now();
    loadChannels();
    loadState(false);
  }, 15000);
});

onUnmounted(() => {
  window.removeEventListener("resize", syncInputHeight);
  window.removeEventListener("keydown", onWindowKeydown);
  if (pollTimer) clearInterval(pollTimer);
  if (limitNoticeTimer) clearTimeout(limitNoticeTimer);
});
</script>

<template>
  <div class="chat-layout" data-testid="chatroom-panel">
    <!-- 左栏：聊天室切换、在线席位 & 子任务线程 -->
    <aside class="chat-sidebar">
      <div class="card" style="padding: 12px; margin-bottom: 12px" data-testid="channel-list-card">
        <div class="row" style="justify-content: space-between; margin-bottom: 8px">
          <strong style="font-size: 14px">聊天室（{{ channels.length }}）</strong>
          <button
            class="btn primary"
            data-testid="toggle-new-channel-btn"
            style="padding: 2px 8px; font-size: 12px"
            @click="showNewChannel = !showNewChannel"
          >
            {{ showNewChannel ? "取消" : "+ 新建" }}
          </button>
        </div>

        <div v-if="showNewChannel" class="row" style="margin-bottom: 8px; gap: 6px">
          <input
            v-model="newChannelTopic"
            data-testid="new-channel-topic-input"
            placeholder="主题（可选，Alt+Enter 创建）"
            style="flex: 1; padding: 5px 8px; font-size: 12px"
            @keydown="onNewChannelKeydown"
          />
          <button
            class="btn primary"
            data-testid="create-channel-btn"
            :disabled="creatingChannel"
            style="padding: 5px 10px; font-size: 12px"
            @click="createChannel"
          >
            创建
          </button>
        </div>

        <div style="max-height: 150px; overflow-y: auto">
          <div
            v-for="ch in channels"
            :key="ch.channel_id"
            class="channel-item"
            :class="{ selected: channelId === ch.channel_id }"
            @click="selectChannel(ch.channel_id)"
          >
            <div class="row" style="justify-content: space-between; gap: 4px; flex-wrap: nowrap">
              <div style="min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 12px">
                <strong v-if="/^\d+$/.test(ch.channel_id)">#{{ ch.channel_id }}</strong>
                <strong v-else>主</strong>
                · {{ ch.name }}
              </div>
              <div class="row" style="gap: 4px; flex-shrink: 0">
                <span class="muted" style="font-size: 11px">{{ ch.active_members }}人</span>
                <button
                  v-if="ch.channel_id !== 'lobby'"
                  class="btn"
                  style="padding: 0 5px; font-size: 11px; color: var(--danger)"
                  @click.stop="confirmDeleteChannel(ch)"
                >
                  删
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="card" style="padding: 12px; margin-bottom: 12px">
        <div class="row" style="justify-content: space-between; margin-bottom: 8px; gap: 6px">
          <strong style="font-size: 14px">在线 AI 席位（{{ onlineCount }}/{{ members.length }}）</strong>
          <div class="row" style="gap: 4px">
            <button
              v-if="otherChannels.length"
              class="btn"
              style="padding: 2px 7px; font-size: 11px"
              data-testid="open-copy-tags-btn"
              @click="openCopyTagsModal"
            >
              复制标签
            </button>
            <button class="btn" style="padding: 2px 8px; font-size: 12px" @click="showGuides = !showGuides">
              {{ showGuides ? "收起上线指令" : "上线指令" }}
            </button>
          </div>
        </div>

        <div v-if="defaultJoinPrompt" class="guide-item" style="margin-bottom: 8px; border: 1px solid var(--border)">
          <div class="row" style="justify-content: space-between; gap: 4px">
            <span style="font-size: 12px"><strong>通用上线指令</strong></span>
            <button
              class="btn primary"
              style="padding: 2px 8px; font-size: 11px"
              data-testid="copy-default-join-btn"
              @click="copyText(defaultJoinPrompt, '通用上线指令')"
            >
              复制默认指令
            </button>
          </div>
          <div class="muted" style="font-size: 11px; margin-top: 2px">不指定席位与侧重，服务端按 A→Z 顺延分配空席</div>
        </div>

        <div v-if="members.length === 0" class="muted" style="font-size: 12px; margin-bottom: 8px">
          还没有 AI 上线。复制上方「默认指令」（或展开指定席位「上线指令」），粘贴到各 IDE 聊天窗口即可长期保持心跳待命。
        </div>

        <div v-for="m in members" :key="m.member_id" class="seat-card" :class="{ stale: !isSeatDispatchable(m) }">
          <div class="row" style="justify-content: space-between; gap: 4px">
            <div class="row" style="gap: 6px; min-width: 0">
              <span class="dot" :class="m.online_status.toLowerCase()"></span>
              <strong>{{ m.seat }} · {{ m.display_name }}</strong>
              <span
                v-if="m.is_host"
                class="badge host-badge"
                style="font-size: 10px; padding: 1px 6px"
                data-testid="seat-host-badge"
                title="本频道主持人：正常任务由主持人接收、分配并汇总结果"
              >
                主持人
              </span>
              <span
                v-if="m.protected"
                class="badge ok"
                style="font-size: 10px; padding: 1px 6px"
                title="该席位经手动重新邀请恢复，旧上线指令无法挤占；主动换席需点击「换席邀请」"
              >
                {{ m.invite_pending ? "受保护·已邀换席" : "受保护席位" }}
              </span>
            </div>
            <span v-if="isWorkingHeartbeatExpired(m)" class="badge warn" style="font-size: 10px; padding: 1px 6px">
              心跳超时·暂不可新派单
            </span>
            <span v-else-if="!isSeatDispatchable(m)" class="badge danger" style="font-size: 10px; padding: 1px 6px">
              心跳过期·不可派单
            </span>
            <span v-else class="muted" style="font-size: 11px">{{ statusLabel[m.online_status] || m.online_status }}</span>
          </div>
          <div class="muted" style="font-size: 11px; margin-top: 3px">
            <span v-if="m.role_hint">{{ m.role_hint }} ｜ </span>
            活跃 {{ m.idle_seconds }}s 前 ｜ 空等 {{ m.empty_waits }} 次
          </div>
          <div v-if="!isSeatDispatchable(m)" class="seat-stale-hint">
            {{
              isWorkingHeartbeatExpired(m)
                ? `长任务心跳超时（>${workingHeartbeatExpireSeconds}s），暂不可新派单，请等待回传或同席重连。`
                : staleBusySeats.has(m.seat.toUpperCase())
                  ? "长任务心跳过期，当前不可派单，请复制唤醒词或同席重连。"
                  : "心跳已过期，当前不可派单，请复制唤醒词或同席重连。"
            }}
          </div>
          <div
            v-if="getMemberTags(m).length"
            class="seat-tags"
            title="点击编辑标签"
            data-testid="seat-tags-list"
            @click="openTagEditor(m)"
          >
            <span v-for="tag in getMemberTags(m)" :key="tag" class="seat-tag" :class="seatTagClass(tag)">
              {{ tag }}
            </span>
          </div>
          <div class="row" style="margin-top: 6px; gap: 6px">
            <button class="btn" style="padding: 2px 7px; font-size: 11px" data-testid="seat-tags-btn" @click="openTagEditor(m)">
              {{ getMemberTags(m).length ? "改标签" : "+ 标签" }}
            </button>
            <button
              class="btn"
              style="padding: 2px 7px; font-size: 11px"
              :disabled="savingHostSeat"
              :data-testid="`seat-host-btn-${m.seat}`"
              :title="m.is_host ? '取消本频道主持人标识' : '设为本频道主持人：正常任务将由该席位接收、分配并汇总结果'"
              @click="setChannelHost(m.is_host ? '' : m.seat)"
            >
              {{ m.is_host ? "取消主持" : "设为主持人" }}
            </button>
            <button class="btn" style="padding: 2px 7px; font-size: 11px" @click="copyText(m.wakeup_prompt, `${m.seat} 席唤醒词`)">
              复制唤醒词
            </button>
            <button
              v-if="m.protected"
              class="btn"
              style="padding: 2px 7px; font-size: 11px"
              :disabled="reinvitingSeat === m.seat"
              :data-testid="`member-reinvite-btn-${m.seat}`"
              :title="m.invite_pending ? '重新生成并复制换席指令，旧邀请码会被轮换' : '生成并复制带一次性授权的换席指令，用于主动替换当前受保护会话'"
              @click="reinviteSeat(m.seat)"
            >
              {{ reinvitingSeat === m.seat ? "生成中..." : "换席邀请" }}
            </button>
            <button
              class="btn"
              style="padding: 2px 7px; font-size: 11px"
              :disabled="!isSeatDispatchable(m)"
              :title="isSeatDispatchable(m) ? '' : '心跳过期，当前不可派单'"
              @click="toggleTargetSeat(m.seat)"
            >
              {{ !isSeatDispatchable(m) ? "不可派单" : targetSeats.includes(m.seat) ? "取消@" : `@${m.seat}` }}
            </button>
            <button class="btn" style="padding: 2px 7px; font-size: 11px; color: var(--danger)" @click="confirmRemoveMember(m)">
              移除
            </button>
          </div>
        </div>

        <div v-if="removedSeats.length" style="margin-top: 8px; border-top: 1px dashed var(--border); padding-top: 8px">
          <div class="muted" style="font-size: 11px; margin-bottom: 6px">
            已移除席位（禁自动重连，可重新邀请或永久移除释放）：
          </div>
          <div v-for="r in removedSeats" :key="r.seat" class="guide-item">
            <div class="row" style="justify-content: space-between; gap: 4px">
              <span style="font-size: 12px">
                <strong>{{ r.seat }} 席 · {{ r.display_name || `${r.seat} 席` }}</strong>
              </span>
              <span v-if="r.invite_pending" class="badge warn" style="font-size: 10px; padding: 1px 6px">已邀请·待上线</span>
              <span v-else class="badge danger" style="font-size: 10px; padding: 1px 6px">已移除·禁重连</span>
            </div>
            <div class="muted" style="font-size: 11px; margin-top: 2px">
              <span v-if="r.role_hint">{{ r.role_hint }} ｜ </span>
              <span v-if="r.removed_at">移除于 {{ formatTime(r.removed_at) }}</span>
              <span v-if="r.invite_pending && r.invited_at"> ｜ 已邀请于 {{ formatTime(r.invited_at) }}</span>
            </div>
            <div class="row" style="margin-top: 4px; gap: 6px">
              <button
                class="btn primary"
                style="padding: 2px 8px; font-size: 11px"
                :disabled="reinvitingSeat === r.seat"
                :data-testid="`reinvite-seat-${r.seat}`"
                :title="r.invite_pending ? '重新生成并弹出新的上线指令，旧邀请码会被轮换' : '生成并弹出带一次性授权的上线指令'"
                @click="reinviteSeat(r.seat)"
              >
                {{ reinvitingSeat === r.seat ? "生成中..." : "重新邀请" }}
              </button>
              <button
                class="btn danger"
                style="padding: 2px 8px; font-size: 11px"
                :disabled="releasingSeat === r.seat"
                :data-testid="`release-seat-${r.seat}`"
                title="永久移除并释放该席位：清除锁定，其他会话可重新占用"
                @click="releaseSeat(r.seat)"
              >
                {{ releasingSeat === r.seat ? "释放中..." : "永久移除" }}
              </button>
            </div>
          </div>
        </div>

        <div v-if="displayedGuides.length" style="margin-top: 8px; border-top: 1px dashed var(--border); padding-top: 8px">
          <div class="muted" style="font-size: 11px; margin-bottom: 6px">
            {{ showGuides ? "全部预设席位上线指令（只需连一次）：" : "待上线席位（可先预打标，上线后自动继承）：" }}
          </div>
          <div v-for="g in displayedGuides" :key="g.seat" class="guide-item">
            <div class="row" style="justify-content: space-between; gap: 4px">
              <span style="font-size: 12px">
                <strong>{{ g.display_name }}</strong>
                <span
                  v-if="hostSeatOfChannel === g.seat"
                  class="badge host-badge"
                  style="font-size: 10px; padding: 1px 6px; margin-left: 4px"
                  data-testid="guide-host-badge"
                >
                  主持人
                </span>
                <span
                  v-if="(g.removed || g.protected) && g.invite_pending"
                  class="badge warn"
                  style="font-size: 10px; padding: 1px 6px; margin-left: 4px"
                >
                  {{ g.removed ? "已邀请·待上线" : "已邀请·待换席" }}
                </span>
                <span
                  v-else-if="g.removed"
                  class="badge danger"
                  style="font-size: 10px; padding: 1px 6px; margin-left: 4px"
                >
                  已移除·需重新邀请
                </span>
                <span
                  v-else-if="g.protected"
                  class="badge ok"
                  style="font-size: 10px; padding: 1px 6px; margin-left: 4px"
                >
                  受保护·需重新邀请
                </span>
              </span>
              <div class="row" style="gap: 4px">
                <button
                  class="btn"
                  style="padding: 2px 7px; font-size: 11px"
                  data-testid="guide-tags-btn"
                  @click="openTagEditor(g)"
                >
                  {{ getGuideTags(g).length ? "改标签" : "预打标" }}
                </button>
                <button
                  class="btn"
                  style="padding: 2px 7px; font-size: 11px"
                  :disabled="savingHostSeat"
                  :data-testid="`guide-host-btn-${g.seat}`"
                  @click="setChannelHost(hostSeatOfChannel === g.seat ? '' : g.seat)"
                >
                  {{ hostSeatOfChannel === g.seat ? "取消主持" : "设为主持人" }}
                </button>
                <button
                  v-if="g.removed || g.protected"
                  class="btn primary"
                  style="padding: 2px 8px; font-size: 11px"
                  :disabled="reinvitingSeat === g.seat"
                  :data-testid="`guide-reinvite-btn-${g.seat}`"
                  @click="reinviteSeat(g.seat)"
                >
                  {{ reinvitingSeat === g.seat ? "生成中..." : g.protected && !g.removed ? "换席邀请" : "重新邀请" }}
                </button>
                <button v-else class="btn" style="padding: 2px 8px; font-size: 11px" @click="copyText(g.prompt, `${g.seat} 席上线指令`)">
                  复制上线指令
                </button>
              </div>
            </div>
            <div class="muted" style="font-size: 11px; margin-top: 2px">{{ g.role_hint }}</div>
            <div v-if="g.removed" class="muted" style="font-size: 11px; margin-top: 2px; color: var(--danger)">
              该席位已被移除并禁止自动重连：原上线指令会被服务端 403 拦截，请点击「重新邀请」生成并复制带一次性授权的新指令。
            </div>
            <div v-else-if="g.protected" class="muted" style="font-size: 11px; margin-top: 2px; color: var(--danger)">
              该席位当前受保护：无授权的旧上线指令会被服务端 403 拦截，主动换席请点击「重新邀请」生成并复制带一次性授权的新指令。
            </div>
            <div
              v-if="getGuideTags(g).length"
              class="seat-tags"
              title="点击编辑预打标签"
              data-testid="guide-tags-list"
              @click="openTagEditor(g)"
            >
              <span v-for="tag in getGuideTags(g)" :key="tag" class="seat-tag" :class="seatTagClass(tag)">
                {{ tag }}
              </span>
            </div>
          </div>
        </div>
      </div>

      <!-- 子任务线程列表 -->
      <div class="card" style="padding: 12px; margin-bottom: 0">
        <div class="row" style="justify-content: space-between; margin-bottom: 8px">
          <strong style="font-size: 14px">协作任务（{{ activeThreads.length }} 进行中）</strong>
          <button
            v-if="selectedThreadId"
            class="btn"
            style="padding: 2px 8px; font-size: 11px"
            @click="selectedThreadId = null"
          >
            回主群聊
          </button>
        </div>
        <div v-if="!threads.length" class="muted" style="font-size: 12px">暂无任务。选择单轮问答、讨论方案、独立审查或盲交揭晓即可发起。</div>
        <div style="max-height: 280px; overflow-y: auto">
          <div
            v-for="th in threads"
            :key="th.thread_id"
            class="thread-item"
            :class="{ selected: selectedThreadId === th.thread_id }"
            @click="selectedThreadId = selectedThreadId === th.thread_id ? null : th.thread_id"
          >
            <div class="row" style="justify-content: space-between; gap: 4px">
              <span class="badge" :class="getThreadBadge(th).cls">
                {{ getThreadBadge(th).text }}
              </span>
              <div class="row" style="gap: 4px">
                <button
                  v-if="getDelegateResultAction(th)"
                  class="btn"
                  style="padding: 1px 6px; font-size: 11px"
                  @click.stop="openThread(th.thread_id)"
                >
                  {{ getDelegateResultAction(th) }}
                </button>
                <button
                  v-if="th.kind === 'BLIND' && th.status === 'ACTIVE'"
                  class="btn primary"
                  style="padding: 1px 6px; font-size: 11px"
                  :disabled="revealingThreadId === th.thread_id"
                  :data-testid="`reveal-blind-btn-${th.thread_id}`"
                  @click.stop="confirmRevealBlind(th)"
                >
                  {{ revealingThreadId === th.thread_id ? "揭晓中..." : "提前揭晓" }}
                </button>
                <button
                  v-if="th.status === 'ACTIVE'"
                  class="btn"
                  style="padding: 1px 6px; font-size: 11px; color: var(--danger)"
                  @click.stop="cancelThread(th.thread_id)"
                >
                  结束
                </button>
              </div>
            </div>
            <div style="font-size: 12px; margin-top: 4px">{{ th.topic }}</div>
            <div v-if="th.status === 'ACTIVE' && th.offline_pending?.length" style="color: var(--danger); font-size: 11px; margin-top: 3px; font-weight: 500">
              长任务心跳过期（不可派单）：{{ th.offline_pending.join("/") }} 席，请同席重连或结束任务后重新派发。
            </div>
            <div v-if="th.kind === 'DELEGATE'" class="muted row" style="font-size: 11px; margin-top: 2px; gap: 2px 6px">
              <span style="white-space: nowrap">{{ formatDelegateRoute(th) }}</span>
              <span v-if="getDelegateTaskSummary(th)" style="white-space: nowrap">｜ {{ getDelegateTaskSummary(th) }}</span>
              <span v-if="formatDelegateElapsed(th)" style="white-space: nowrap">｜ {{ formatDelegateElapsed(th) }}</span>
            </div>
            <div v-else class="muted" style="font-size: 11px; margin-top: 2px">
              参与: {{ th.participants.join("/") }}
              <span v-if="th.host_seat && th.kind !== 'QA'"> ｜ 主持 {{ th.host_seat }}</span>
            </div>
          </div>
        </div>
      </div>
    </aside>

    <!-- 右栏：群聊主时间线 + 底部总控输入框 -->
    <section class="card chat-main">
      <div class="chat-header row" style="justify-content: space-between">
        <div style="min-width: 0; flex: 1">
          <strong style="font-size: 15px">
            {{ headerTitle }}
          </strong>
          <div class="muted" style="font-size: 12px">
            {{
              selectedThreadId
                ? "仅已完成的任务可追问。点左侧「回主群聊」可发起新任务。"
                : "自由聊天不会发起任务。@ 席位可提醒对方，消息在群内公开。"
            }}
          </div>
          <div v-if="!selectedThreadId" class="row" style="gap: 6px 10px; margin-top: 4px; flex-wrap: wrap; align-items: center">
            <span
              v-if="hostSeatOfChannel"
              class="badge host-badge"
              data-testid="channel-host-badge"
              style="font-size: 10px; padding: 1px 6px"
              title="已指定频道主持人：正常任务由主持人接收、分配并汇总结果"
            >
              主持人 {{ hostSeatOfChannel }} 席
            </span>
            <span
              v-if="clearedBeforeSeq > 0"
              class="badge"
              data-testid="cleared-seq-badge"
              style="font-size: 10px; padding: 1px 6px"
            >
              已归档清屏至 #{{ clearedBeforeSeq }}
            </span>
            <label
              class="row"
              style="gap: 4px; font-size: 12px; cursor: pointer; flex-shrink: 0"
              :title="freeDiscussion ? '点击关闭本频道自由讨论' : '点击开启本频道自由讨论（默认关闭）'"
            >
              <input
                type="checkbox"
                data-testid="free-discussion-toggle"
                :checked="freeDiscussion"
                :disabled="togglingFreeDiscussion"
                style="width: auto"
                @change="toggleFreeDiscussion"
              />
              <strong>自由讨论（AI 互见）：{{ freeDiscussion ? "已开启" : "已关闭" }}</strong>
              <span class="badge" data-testid="free-discussion-scope-tag" style="font-size: 10px; padding: 1px 6px">频道级</span>
            </label>
            <span
              v-if="freeDiscussionQuotaLabel"
              class="badge"
              :class="freeDiscussionLimit !== null && (freeDiscussionUsed ?? 0) >= freeDiscussionLimit ? 'warn' : 'ok'"
              data-testid="free-discussion-quota"
              style="font-size: 10px; padding: 1px 6px"
            >
              {{ freeDiscussionQuotaLabel }}
            </span>
            <span class="row" style="gap: 4px; align-items: center; flex-shrink: 0">
              <label class="muted" style="font-size: 11px" for="free-discussion-limit-input">广播上限</label>
              <input
                id="free-discussion-limit-input"
                type="number"
                min="1"
                max="200"
                step="1"
                v-model="freeDiscussionLimitDraft"
                data-testid="free-discussion-limit-input"
                :disabled="savingFreeDiscussionLimit"
                style="width: 64px; padding: 2px 6px; font-size: 11px"
                title="频道级自由讨论每次用户群聊后的 AI 广播上限（1~200）"
                @focus="editingFreeDiscussionLimit = true"
                @blur="editingFreeDiscussionLimit = false"
                @keydown.enter.prevent="saveFreeDiscussionLimit"
              />
              <button
                class="btn"
                style="padding: 2px 8px; font-size: 11px"
                data-testid="free-discussion-limit-save"
                :disabled="savingFreeDiscussionLimit"
                @click="saveFreeDiscussionLimit"
              >
                {{ savingFreeDiscussionLimit ? "保存中..." : "保存" }}
              </button>
            </span>
            <span class="muted" data-testid="free-discussion-hint" style="font-size: 11px">
              {{
                freeDiscussion
                  ? `互见范围：同频道在线 AI 席位互见群聊发言（任务线程消息不互见）；每次用户群聊后最多 ${freeDiscussionLimit ?? 30} 条 AI 广播，每发一条用户群聊自动重置额度，无新信息请精简发言。`
                  : `默认关闭，AI 之间互不可见；开启后互见范围：同频道在线 AI 席位互见群聊发言（任务线程消息不互见），每次用户群聊后最多 ${freeDiscussionLimit ?? 30} 条 AI 广播，每发一条用户群聊自动重置额度，无新信息请精简发言。`
              }}
            </span>
          </div>
          <div v-if="archiveNotice" class="muted" data-testid="archive-notice" style="font-size: 11px; margin-top: 3px">
            {{ archiveNotice }}
          </div>
        </div>
        <div class="row" style="gap: 6px; flex-shrink: 0">
          <button
            class="btn danger"
            style="font-size: 12px"
            data-testid="dissolve-channel-btn"
            :disabled="dissolving"
            title="以你的身份向所有在线席位发送下线通知，让各 AI 自行下线（不删除聊天室与历史）"
            @click="dissolveChannel"
          >
            {{ dissolving ? "发送中..." : "结束解散" }}
          </button>
          <button
            class="btn"
            style="font-size: 12px"
            data-testid="archive-clear-btn"
            :disabled="archiving"
            title="归档当前聊天室消息并清空界面显示（不影响在线席位与进行中任务）"
            @click="confirmArchiveClear"
          >
            {{ archiving ? "归档中..." : "归档清屏" }}
          </button>
          <button
            v-if="archivesTotal > 0"
            class="btn"
            style="font-size: 12px"
            data-testid="open-archives-btn"
            @click="openArchivesModal"
          >
            归档记录（{{ archivesTotal }}）
          </button>
          <button class="btn" style="font-size: 12px" @click="loadState(true)">刷新</button>
        </div>
      </div>

      <div ref="listEl" class="chat-messages">
        <div v-if="delegateSummaryFallback" class="msg-bubble ai conclusion" style="margin-bottom: 10px">
          <div class="row" style="justify-content: space-between; margin-bottom: 4px">
            <span class="badge ok">委派结果摘要</span>
            <button class="btn" style="padding: 1px 6px; font-size: 11px" @click="copyText(delegateSummaryFallback, '委派结果')">
              复制结果
            </button>
          </div>
          <div class="md-body msg-md" v-html="renderMd(delegateSummaryFallback)"></div>
        </div>
        <div v-if="!visibleMessages.length && !delegateSummaryFallback" class="muted" style="text-align: center; padding: 48px 16px">
          还没有消息。让 IDE 窗口连上线后，你可以在下方直接说：<br />
          「你们审核一下 src/auth.py 代码」或「A 你作为主持人商量一个缓存方案出来」
        </div>

        <div
          v-for="msg in visibleMessages"
          :key="msg.seq"
          class="msg-row"
          :class="{
            user: msg.sender_type === 'USER',
            system: msg.sender_type === 'SYSTEM',
            ai: msg.sender_type === 'AI',
          }"
          data-testid="chat-message"
        >
          <div v-if="msg.sender_type === 'SYSTEM'" class="msg-system">
            {{ msg.content }}
          </div>
          <div v-else-if="msg.sender_type === 'USER'" class="msg-bubble user">
            <div class="msg-meta">我 <span v-if="!msg.thread_id && msg.target_seats.length">→ {{ msg.target_seats.join("、") }}</span> · {{ formatTime(msg.created_at) }}</div>
            <div style="white-space: pre-wrap">{{ msg.content }}</div>
          </div>
          <div v-else class="msg-bubble ai" :class="{ conclusion: msg.msg_type === 'CONCLUSION', private: msg.visibility === 'PRIVATE' }">
            <div class="row" style="justify-content: space-between; margin-bottom: 4px">
              <div class="row" style="gap: 6px">
                <span class="badge">{{ msg.sender_seat }}</span>
                <strong style="font-size: 13px">{{ msg.sender_name || msg.sender_seat }}</strong>
                <span v-if="msg.target_seats.length" class="badge">
                  {{ msg.msg_type === 'DELEGATE' ? '委派' : msg.msg_type === 'RESULT' ? '交付' : '提醒' }} → {{ msg.target_seats.join("、") }}
                </span>
                <span v-if="msg.msg_type === 'CONCLUSION'" class="badge ok">最终结论</span>
                <span v-else-if="msg.msg_type === 'REVIEW_FINDING'" class="badge warn">独立审查</span>
                <span v-else-if="msg.visibility === 'PRIVATE'" class="badge">待揭晓</span>
                <span
                  v-if="msg.sender_type === 'AI' && msg.meta?.free_discussion_limit_reached === true"
                  class="badge warn"
                  style="font-size: 10px; padding: 1px 6px"
                  title="本轮 AI 广播已达上限，该条发言未广播给其他席位"
                >
                  未广播 · 已达上限
                </span>
              </div>
              <div class="row" style="gap: 6px">
                <button
                  v-if="msg.msg_type === 'CONCLUSION'"
                  class="btn"
                  style="padding: 1px 6px; font-size: 11px"
                  @click="copyText(msg.content, '结论 Markdown')"
                >
                  复制结论
                </button>
                <span class="muted" style="font-size: 11px">{{ formatTime(msg.created_at) }}</span>
              </div>
            </div>
            <div class="md-body msg-md" v-html="renderMd(msg.content)"></div>
          </div>
        </div>
      </div>

      <!-- 底部总控输入栏（自然语言 + 快捷模式双模式） -->
      <div class="chat-composer">
        <div v-if="!selectedThreadId" class="row" style="margin-bottom: 8px; gap: 6px">
          <button class="filter-pill" :class="{ active: sendMode === 'chat' }" @click="sendMode = 'chat'">自由聊天</button>
          <button class="filter-pill" :class="{ active: sendMode === 'qa' }" @click="sendMode = 'qa'">单轮问答</button>
          <button class="filter-pill" :class="{ active: sendMode === 'discuss' }" @click="sendMode = 'discuss'">讨论方案</button>
          <button class="filter-pill" :class="{ active: sendMode === 'review' }" @click="sendMode = 'review'">独立审查</button>
          <button
            class="filter-pill"
            value="blind"
            data-testid="mode-blind"
            :class="{ active: sendMode === 'blind' }"
            @click="sendMode = 'blind'"
          >
            盲交揭晓
          </button>
          <span v-if="sendMode === 'blind'" class="muted" data-testid="blind-mode-hint" style="font-size: 11px">
            盲交模式：各席提交前互不可见，全员交齐自动揭晓，或可手动提前揭晓
          </span>
          <span
            v-if="hostFlowActive"
            class="badge host-badge"
            data-testid="host-flow-hint"
            style="font-size: 10px; padding: 1px 6px"
          >
            主持人 {{ hostSeatOfChannel }} 席接收/分配/汇总
          </span>
          <span
            v-else-if="hostSeatOfChannel && !hostDispatchable && ['qa', 'discuss', 'review'].includes(sendMode)"
            class="badge warn"
            data-testid="host-offline-hint"
            style="font-size: 10px; padding: 1px 6px"
          >
            主持人 {{ hostSeatOfChannel }} 席不在线，任务将按原流程派发
          </span>

          <label v-if="(sendMode === 'discuss' || sendMode === 'review') && !hostFlowActive" title="取消勾选后，独立意见收齐即由主持人总结">
            <input type="checkbox" v-model="crossReview" style="width: auto" /> 交叉讨论
          </label>
          <select
            v-if="sendMode === 'discuss' || sendMode === 'review'"
            v-model="hostSeat"
            data-testid="host-seat-select"
            style="width: auto; max-width: 100%; padding: 3px 8px; font-size: 12px"
          >
            <option value="">
              主持人: 自动{{
                hostSeatOfChannel
                  ? hostDispatchable
                    ? `（${hostSeatOfChannel} 席）`
                    : `（${hostSeatOfChannel} 席离线）`
                  : ""
              }}
            </option>
            <option
              v-for="m in members"
              :key="m.seat"
              :value="m.seat"
              :disabled="!isSeatDispatchable(m)"
            >
              {{ formatHostOption(m) }}
            </option>
          </select>

          <input
            v-if="sendMode === 'review'"
            v-model="targetPath"
            placeholder="可选：审查文件/目录路径"
            style="width: 190px; padding: 4px 8px; font-size: 12px"
          />

          <span v-if="targetSeats.length" class="badge" style="cursor: pointer" @click="targetSeats = []">
            {{ sendMode === "chat" ? "提醒" : "参与" }} {{ targetSeats.join(", ") }} ×
          </span>
        </div>

        <div class="row" style="gap: 8px; align-items: flex-end">
          <textarea
            ref="inputEl"
            v-model="inputText"
            rows="3"
            class="chat-input"
            data-testid="chat-input"
            :placeholder="selectedThreadId ? '输入追问内容（Option/Alt+Enter 发送，Enter 换行）' : sendMode === 'chat' ? '公开聊天，@B 仅提醒 B，未点名时默认全体响应（Alt+Enter 发送）' : sendMode === 'blind' ? '输入盲交内容（提交前互不可见），未指定参与者时默认全员参与（Alt+Enter 发送）' : '输入任务内容，未指定参与者时默认全员参与（Alt+Enter 发送）'"
            @input="syncInputHeight"
            @keydown="onInputKeydown"
          ></textarea>
          <button class="btn primary" data-testid="chat-send-btn" :disabled="sending || followupBlocked || !inputText.trim()" @click="sendMessage" style="height: 46px; padding: 0 18px">
            {{ sending ? "发送中..." : selectedThreadId ? "追问" : sendMode === "chat" ? "发送" : sendMode === "blind" ? "发起盲交" : "发起任务" }}
          </button>
        </div>

        <div class="row" style="margin-top: 6px; gap: 6px">
          <span class="muted" style="font-size: 11px">快捷示例：</span>
          <button class="example-chip" @click="fillExample('review', '你们各自独立审核一下这个项目的关键代码，讨论后给我结论')">
            独立审查代码
          </button>
          <button class="example-chip" @click="fillExample('discuss', 'A 席位你作为主持人，大家一起商量一个可落地的方案出来')">
            A 主持商量方案
          </button>
          <button class="example-chip" @click="fillExample('qa', '@B 这里最大的风险点是什么？')">
            点名 @B 提问
          </button>
        </div>

        <p v-if="selectedHostUnreachable" class="muted" style="color: var(--danger); margin: 6px 0 0; font-size: 12px">
          所选主持人 {{ hostSeat }} 席心跳过期不可派单，请改选在线席位或切换为自动。
        </p>
        <p v-if="unreachableTargetSeats.length" class="muted" style="color: var(--danger); margin: 6px 0 0; font-size: 12px">
          所选目标席位 {{ unreachableTargetSeats.join("、") }} 心跳超时暂不可派单，请取消勾选或等待重连。
        </p>
        <p v-if="errorMsg" class="muted" style="color: var(--danger); margin: 6px 0 0">{{ errorMsg }}</p>
      </div>
    </section>

    <!-- 从指定频道复制席位标签弹层 -->
    <div v-if="showCopyTagsModal" class="modal-mask" data-testid="copy-tags-modal" @click.self="closeCopyTagsModal">
      <div class="modal-box tag-modal" role="dialog" aria-modal="true">
        <div class="row" style="justify-content: space-between; margin-bottom: 10px">
          <strong style="font-size: 15px">从其他频道复制席位标签</strong>
          <button class="btn" style="padding: 2px 8px; font-size: 12px" :disabled="copyingTags" @click="closeCopyTagsModal">
            关闭
          </button>
        </div>

        <div class="muted" style="font-size: 12px; margin-bottom: 10px">
          目标频道：<strong>{{ currentChannelName }}（{{ channelId }}）</strong>。目标席位已有标签默认不勾选，避免静默覆盖。
        </div>

        <div class="tag-section-label">选择来源频道</div>
        <select
          v-model="copySourceChannelId"
          data-testid="copy-source-channel-select"
          :disabled="loadingCopySource || copyingTags"
          style="margin-bottom: 12px; padding: 6px 8px; font-size: 12px"
          @change="loadCopySourceTags(copySourceChannelId)"
        >
          <option v-for="ch in otherChannels" :key="ch.channel_id" :value="ch.channel_id">
            {{ /^\d+$/.test(ch.channel_id) ? `#${ch.channel_id}` : "主" }} · {{ ch.name }}
          </option>
        </select>

        <div v-if="loadingCopySource" class="muted" style="font-size: 12px; padding: 12px 0">正在读取来源频道标签...</div>
        <div v-else-if="!copyCandidates.length" class="muted" style="font-size: 12px; padding: 12px 0">
          来源频道暂无可复制的席位标签。
        </div>
        <div v-else class="copy-candidate-list">
          <label
            v-for="item in copyCandidates"
            :key="item.seat"
            class="copy-candidate-item"
            :data-testid="`copy-candidate-${item.seat}`"
          >
            <input type="checkbox" v-model="item.selected" :disabled="copyingTags" style="width: auto; margin-top: 2px" />
            <div style="flex: 1; min-width: 0">
              <div class="row" style="justify-content: space-between; gap: 4px">
                <strong style="font-size: 12px">{{ item.seat }} 席 · {{ item.displayName }}</strong>
                <span v-if="item.targetTags.length" class="badge warn" style="font-size: 10px; padding: 1px 6px">
                  已有标签·勾选覆盖
                </span>
                <span v-else class="badge ok" style="font-size: 10px; padding: 1px 6px">当前为空</span>
              </div>
              <div class="seat-tags" style="cursor: default; margin-top: 4px">
                <span v-for="tag in item.sourceTags" :key="tag" class="seat-tag" :class="seatTagClass(tag)">
                  {{ tag }}
                </span>
              </div>
              <div v-if="item.targetTags.length" class="muted" style="font-size: 11px; margin-top: 3px">
                当前已有：{{ item.targetTags.join(" / ") }}
              </div>
            </div>
          </label>
        </div>

        <p v-if="copyTagsError" class="muted" style="color: var(--danger); font-size: 12px; margin: 8px 0 0">
          {{ copyTagsError }}
        </p>

        <div class="row tag-modal-footer">
          <span class="muted" style="font-size: 12px">已选 {{ selectedCopyCount }} 席</span>
          <div class="row" style="gap: 8px">
            <button type="button" class="btn" style="font-size: 12px" :disabled="copyingTags" @click="closeCopyTagsModal">
              取消
            </button>
            <button
              type="button"
              class="btn primary"
              style="font-size: 12px"
              data-testid="confirm-copy-tags-btn"
              :disabled="copyingTags || !selectedCopyCount"
              @click="executeCopyTags"
            >
              {{ copyingTags ? "复制中..." : `确认复制（${selectedCopyCount} 席）` }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 重新邀请 / 换席邀请指令展示与复制弹层 -->
    <div v-if="inviteFallback" class="modal-mask" data-testid="invite-prompt-fallback" @click.self="inviteFallback = null">
      <div class="modal-box tag-modal" role="dialog" aria-modal="true">
        <div class="row" style="justify-content: space-between; margin-bottom: 10px">
          <strong style="font-size: 15px">{{ inviteFallback.label || `${inviteFallback.seat} 席重新邀请指令` }}</strong>
          <button class="btn" style="padding: 2px 8px; font-size: 12px" @click="inviteFallback = null">关闭</button>
        </div>
        <div class="muted" style="font-size: 12px; margin-bottom: 8px">
          已生成一次性上线指令（含一次性授权码，请勿公开传播）。点击「复制指令」或手动选中复制：
        </div>
        <textarea
          readonly
          rows="5"
          :value="inviteFallback.prompt"
          data-testid="invite-prompt-fallback-text"
          style="width: 100%; font-size: 12px; box-sizing: border-box"
        ></textarea>
        <div class="row" style="justify-content: flex-end; margin-top: 12px; gap: 8px">
          <button class="btn" @click="inviteFallback = null">关闭</button>
          <button class="btn primary" data-testid="invite-prompt-fallback-copy" @click="retryCopyInvitePrompt">复制指令</button>
        </div>
      </div>
    </div>

    <!-- 席位标签编辑轻量弹层 -->
    <div v-if="editingTagMember" class="modal-mask" data-testid="seat-tags-modal" @click.self="closeTagEditor">
      <div class="modal-box tag-modal" role="dialog" aria-modal="true">
        <div class="row" style="justify-content: space-between; margin-bottom: 10px">
          <strong style="font-size: 15px">
            {{ editingTagMember.seat }} 席标签 · {{ editingTagMember.displayName }}
          </strong>
          <button class="btn" style="padding: 2px 8px; font-size: 12px" :disabled="savingTags" @click="closeTagEditor">
            关闭
          </button>
        </div>

        <div class="muted" style="font-size: 12px; margin-bottom: 10px">
          按当前频道与席位保存（同席重连自动继承）。每组内单选（再点可取消），最多 {{ MAX_SEAT_TAGS }} 个，每个 ≤{{ MAX_TAG_LENGTH }} 字。
        </div>

        <div class="tag-section-label">常用组合（一键套用，保留自定义，需手动保存）</div>
        <div class="row" style="gap: 6px; margin-bottom: 12px">
          <button
            v-for="combo in SEAT_TAG_PRESET_COMBOS"
            :key="combo.label"
            type="button"
            class="btn tag-combo-btn"
            :disabled="savingTags"
            :data-testid="`combo-tag-${combo.label}`"
            @click="applyTagCombo(combo.tags)"
          >
            {{ combo.label }}
          </button>
        </div>

        <div v-for="group in SEAT_TAG_GROUPS" :key="group.key" class="tag-group-row">
          <span class="tag-group-label">{{ group.label }}</span>
          <div class="row" style="gap: 6px; flex: 1; min-width: 0">
            <button
              v-for="preset in group.tags"
              :key="preset"
              type="button"
              class="filter-pill"
              :class="{ active: tagDraft.includes(preset) }"
              :disabled="savingTags"
              :data-testid="`preset-tag-${preset}`"
              @click="togglePresetTag(preset)"
            >
              {{ preset }}
            </button>
          </div>
        </div>

        <div class="tag-section-label">自定义标签</div>
        <div class="row tag-custom-row" style="gap: 6px; margin-bottom: 12px">
          <input
            v-model="customTagInput"
            :maxlength="MAX_TAG_LENGTH"
            :disabled="savingTags"
            data-testid="custom-tag-input"
            placeholder="输入自定义标签，回车添加（≤12字）"
            style="flex: 1; min-width: 0; padding: 6px 8px; font-size: 12px"
            @keydown="onCustomTagKeydown"
          />
          <button
            type="button"
            class="btn"
            style="padding: 6px 10px; font-size: 12px; flex-shrink: 0"
            data-testid="add-custom-tag-btn"
            :disabled="savingTags || !customTagInput.trim()"
            @click="addCustomTag"
          >
            添加
          </button>
        </div>

        <div class="tag-section-label">当前已选（{{ tagDraft.length }}/{{ MAX_SEAT_TAGS }}）</div>
        <div class="tag-draft-box">
          <span v-if="!tagDraft.length" class="muted" style="font-size: 12px">未设置标签（保存将清空）</span>
          <button
            v-for="tag in tagDraft"
            :key="tag"
            type="button"
            class="seat-tag tag-draft-chip"
            :class="seatTagClass(tag)"
            :disabled="savingTags"
            title="点击移除"
            @click="removeDraftTag(tag)"
          >
            <span>{{ tag }}</span>
            <span class="tag-remove-x">×</span>
          </button>
        </div>

        <p v-if="tagErrorMsg" class="muted" style="color: var(--danger); font-size: 12px; margin: 8px 0 0">
          {{ tagErrorMsg }}
        </p>

        <div class="row tag-modal-footer">
          <button
            type="button"
            class="btn"
            style="font-size: 12px"
            data-testid="clear-tags-btn"
            :disabled="savingTags || !tagDraft.length"
            @click="clearDraftTags"
          >
            清空
          </button>
          <div class="row" style="gap: 8px">
            <button type="button" class="btn" style="font-size: 12px" :disabled="savingTags" @click="closeTagEditor">
              取消
            </button>
            <button
              type="button"
              class="btn primary"
              style="font-size: 12px"
              data-testid="save-tags-btn"
              :disabled="savingTags"
              @click="saveSeatTags"
            >
              {{ savingTags ? "保存中..." : "保存" }}
            </button>
          </div>
        </div>
      </div>
    </div>

    <!-- 归档记录查看弹层 -->
    <div v-if="showArchivesModal" class="modal-mask" data-testid="archives-modal" @click.self="showArchivesModal = false">
      <div class="modal-box tag-modal archive-modal" role="dialog" aria-modal="true">
        <div class="row" style="justify-content: space-between; margin-bottom: 10px">
          <strong style="font-size: 15px">归档记录（{{ archiveListTotal || archiveList.length }}）</strong>
          <button class="btn" style="padding: 2px 8px; font-size: 12px" @click="showArchivesModal = false">关闭</button>
        </div>
        <div v-if="archivesLoading && !archiveList.length" class="muted" style="font-size: 12px">加载中...</div>
        <div v-else-if="!archiveList.length" class="muted" style="font-size: 12px">暂无归档记录。</div>
        <div v-else class="archive-list">
          <button
            v-for="a in archiveList"
            :key="a.archive_id"
            type="button"
            class="archive-item"
            :class="{ selected: archiveDetail?.archive_id === a.archive_id }"
            :data-testid="`archive-item-${a.archive_id}`"
            @click="openArchiveDetail(a.archive_id)"
          >
            <strong style="font-size: 12px">#{{ a.first_seq ?? "-" }} ~ #{{ a.last_seq ?? a.up_to_seq }}</strong>
            <span class="muted" style="font-size: 11px">{{ a.message_count }} 条 · {{ formatDateTime(a.created_at) }}</span>
          </button>
        </div>
        <div
          v-if="archiveList.length && archiveList.length < archiveListTotal"
          class="row"
          style="justify-content: center; margin-bottom: 8px"
        >
          <button
            class="btn"
            style="font-size: 12px"
            data-testid="load-more-archives-btn"
            :disabled="archivesLoading"
            @click="loadArchives(true)"
          >
            {{ archivesLoading ? "加载中..." : `加载更多（已加载 ${archiveList.length}/${archiveListTotal}）` }}
          </button>
        </div>
        <div v-if="archiveDetailLoading" class="muted" style="font-size: 12px; padding: 12px 0">正在读取归档消息...</div>
        <div v-else-if="archiveDetail" class="archive-messages">
          <div v-if="!archiveDetail.messages.length" class="muted" style="font-size: 12px">该归档没有消息。</div>
          <div v-for="m in archiveDetail.messages" :key="m.seq" class="archive-msg">
            <div class="muted" style="font-size: 11px">
              #{{ m.seq }} · {{ m.sender_name || m.sender_seat || m.sender_type }} · {{ formatDateTime(m.created_at) }}
            </div>
            <div style="font-size: 12px; white-space: pre-wrap">{{ m.content }}</div>
          </div>
        </div>
      </div>
    </div>

    <div v-if="limitNotice" class="copy-toast" data-testid="free-discussion-limit-toast">{{ limitNotice }}</div>
  </div>
</template>

<style scoped>
.chat-input {
  flex: 1;
  min-height: 76px;
  max-height: min(220px, 30vh);
  line-height: 1.5;
  resize: none;
  overflow-y: hidden;
  box-sizing: border-box;
}

.seat-card.stale {
  border-color: #fecaca;
  background: #fef2f2;
}

.seat-stale-hint {
  margin-top: 4px;
  font-size: 11px;
  color: var(--danger);
  line-height: 1.4;
}

.copy-candidate-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 260px;
  overflow-y: auto;
}

.copy-candidate-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: #f8fafc;
  cursor: pointer;
}

.seat-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 5px;
  cursor: pointer;
}

.seat-tag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  max-width: 100%;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  line-height: 1.45;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  border: 1px solid transparent;
}

.seat-tag.primary {
  background: #dbeafe;
  color: #1d4ed8;
  border-color: #bfdbfe;
}

.seat-tag.ok {
  background: #dcfce7;
  color: #166534;
  border-color: #bbf7d0;
}

.seat-tag.warn {
  background: #fef3c7;
  color: #92400e;
  border-color: #fde68a;
}

.seat-tag.strong {
  background: #ede9fe;
  color: #5b21b6;
  border-color: #ddd6fe;
}

.seat-tag.custom {
  background: #eef2f6;
  color: #334155;
  border-color: #dbe3ec;
}

.tag-modal {
  max-width: 460px;
  max-height: 90dvh;
  overflow-y: auto;
  padding: 16px;
}

.tag-combo-btn {
  padding: 3px 8px;
  font-size: 11px;
  border-style: dashed;
}

.tag-group-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin-bottom: 8px;
}

.tag-group-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--muted);
  line-height: 26px;
  flex-shrink: 0;
  min-width: 28px;
}

.tag-section-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text);
  margin-bottom: 6px;
}

.tag-draft-box {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  min-height: 36px;
  align-items: center;
  padding: 8px;
  border: 1px dashed var(--border);
  border-radius: 8px;
  background: #f8fafc;
}

.tag-draft-chip {
  cursor: pointer;
  padding: 2px 8px;
  font-size: 12px;
}

.tag-remove-x {
  font-weight: 700;
  opacity: 0.75;
}

.tag-modal-footer {
  justify-content: space-between;
  margin-top: 14px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
}

.badge.host-badge {
  background: #fde68a;
  color: #78350f;
  border: 1px solid #f59e0b;
  font-weight: 600;
}

.archive-modal {
  max-width: 640px;
}

.archive-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 170px;
  overflow-y: auto;
  margin-bottom: 10px;
}

.archive-item {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: #f8fafc;
  cursor: pointer;
}

.archive-item.selected {
  border-color: #93c5fd;
  background: #eff6ff;
}

.archive-messages {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 46vh;
  overflow-y: auto;
  border-top: 1px dashed var(--border);
  padding-top: 8px;
}

.archive-msg {
  padding: 6px 8px;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: #fff;
}

@media (max-width: 520px) {
  .tag-modal {
    padding: 14px;
  }
  .tag-custom-row {
    flex-wrap: nowrap;
  }
}

@media (max-height: 720px) {
  .chat-input {
    min-height: 58px;
    max-height: min(140px, 24vh);
  }
}
</style>
