<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from "vue";
import { renderSafeMarkdown } from "../safeMarkdown";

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
}

interface JoinGuide {
  seat: string;
  display_name: string;
  role_hint: string;
  prompt: string;
}

interface ThreadTask {
  assignee_seat: string;
  phase: string;
  state: string;
}

interface ChatThread {
  thread_id: string;
  kind: "QA" | "DISCUSS" | "REVIEW";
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

const props = defineProps<{
  api: <T = any>(path: string, init?: RequestInit) => Promise<T>;
  copyText: (text: string, label?: string) => Promise<void>;
  refreshTick: number;
}>();

const channelId = ref("lobby");
const members = ref<ChatMember[]>([]);
const joinGuides = ref<JoinGuide[]>([]);
const threads = ref<ChatThread[]>([]);
const messages = ref<ChatMessage[]>([]);
const selectedThreadId = ref<string | null>(null);

const inputText = ref("");
const sendMode = ref<"auto" | "qa" | "discuss" | "review">("auto");
const hostSeat = ref("");
const targetSeats = ref<string[]>([]);
const targetPath = ref("");
const sending = ref(false);
const errorMsg = ref("");
const showGuides = ref(false);
const listEl = ref<HTMLElement | null>(null);
let pollTimer: number | null = null;

const activeThreads = computed(() => threads.value.filter((t) => t.status === "ACTIVE"));
const visibleMessages = computed(() => {
  if (!selectedThreadId.value) return messages.value;
  return messages.value.filter((m) => m.thread_id === selectedThreadId.value);
});

const onlineCount = computed(
  () => members.value.filter((m) => m.online_status === "ONLINE" || m.online_status === "WORKING").length
);

const statusLabel: Record<string, string> = {
  ONLINE: "在线待命",
  WORKING: "处理任务中",
  STALE: "心跳超时",
  OFFLINE: "离线",
};

const kindLabel: Record<string, string> = {
  QA: "自由问答",
  DISCUSS: "方案讨论",
  REVIEW: "独立审查",
};

const phaseLabel: Record<string, string> = {
  QA: "等待回复",
  INDEPENDENT: "独立提交中",
  DISCUSSION: "交叉讨论中",
  SYNTHESIZING: "主持人总结中",
  DONE: "已完成",
};

function formatTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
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

function fillExample(mode: "auto" | "qa" | "discuss" | "review", text: string) {
  sendMode.value = mode;
  inputText.value = text;
}

async function scrollToBottom() {
  await nextTick();
  if (listEl.value) {
    listEl.value.scrollTop = listEl.value.scrollHeight;
  }
}

async function loadState(autoScroll = false) {
  try {
    const prevLen = messages.value.length;
    const data = await props.api<{
      members: ChatMember[];
      join_guides: JoinGuide[];
      threads: ChatThread[];
      messages: ChatMessage[];
    }>(`/api/v1/chat/channels/${encodeURIComponent(channelId.value)}/state?after_seq=0&limit=250`);
    members.value = data.members;
    joinGuides.value = data.join_guides;
    threads.value = data.threads;
    messages.value = data.messages;
    if (autoScroll || data.messages.length > prevLen) {
      await scrollToBottom();
    }
  } catch (e: any) {
    errorMsg.value = e.message || "加载聊天室状态失败";
  }
}

async function sendMessage() {
  const txt = inputText.value.trim();
  if (!txt || sending.value) return;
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
          host_seat: hostSeat.value || null,
          target_seats: targetSeats.value.length ? targetSeats.value : null,
          target_path: targetPath.value.trim(),
        }),
      });
    }
    inputText.value = "";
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

async function removeMember(mid: string) {
  try {
    await props.api(`/api/v1/chat/members/${encodeURIComponent(mid)}`, { method: "DELETE" });
    await loadState(false);
  } catch (e: any) {
    errorMsg.value = e.message || "移除席位失败";
  }
}

function onInputKeydown(e: KeyboardEvent) {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
}

watch(
  () => props.refreshTick,
  () => {
    loadState(false);
  }
);

onMounted(() => {
  loadState(true);
  // 定时刷新成员心跳秒数（即使没有新消息也能及时变黄提示超时）
  pollTimer = window.setInterval(() => {
    loadState(false);
  }, 15000);
});

onUnmounted(() => {
  if (pollTimer) clearInterval(pollTimer);
});
</script>

<template>
  <div class="chat-layout" data-testid="chatroom-panel">
    <!-- 左栏：在线席位 & 子任务线程 -->
    <aside class="chat-sidebar">
      <div class="card" style="padding: 12px; margin-bottom: 12px">
        <div class="row" style="justify-content: space-between; margin-bottom: 8px">
          <strong style="font-size: 14px">在线 AI 席位（{{ onlineCount }}/{{ members.length }}）</strong>
          <button class="btn" style="padding: 2px 8px; font-size: 12px" @click="showGuides = !showGuides">
            {{ showGuides ? "收起上线指令" : "上线指令" }}
          </button>
        </div>

        <div v-if="members.length === 0" class="muted" style="font-size: 12px; margin-bottom: 8px">
          还没有 AI 上线。点击上方「上线指令」，把话术粘贴到各 IDE 聊天窗口即可长期保持心跳待命。
        </div>

        <div v-for="m in members" :key="m.member_id" class="seat-card">
          <div class="row" style="justify-content: space-between">
            <div class="row" style="gap: 6px">
              <span class="dot" :class="m.online_status.toLowerCase()"></span>
              <strong>{{ m.seat }} · {{ m.display_name }}</strong>
            </div>
            <span class="muted" style="font-size: 11px">{{ statusLabel[m.online_status] || m.online_status }}</span>
          </div>
          <div class="muted" style="font-size: 11px; margin-top: 3px">
            <span v-if="m.role_hint">{{ m.role_hint }} ｜ </span>
            活跃 {{ m.idle_seconds }}s 前 ｜ 空等 {{ m.empty_waits }} 次
          </div>
          <div class="row" style="margin-top: 6px; gap: 6px">
            <button class="btn" style="padding: 2px 7px; font-size: 11px" @click="copyText(m.wakeup_prompt, `${m.seat} 席唤醒词`)">
              复制唤醒词
            </button>
            <button class="btn" style="padding: 2px 7px; font-size: 11px" @click="toggleTargetSeat(m.seat)">
              {{ targetSeats.includes(m.seat) ? "取消@" : `@${m.seat}` }}
            </button>
            <button class="btn" style="padding: 2px 7px; font-size: 11px; color: var(--danger)" @click="removeMember(m.member_id)">
              移除
            </button>
          </div>
        </div>

        <div v-if="showGuides || members.length === 0" style="margin-top: 8px; border-top: 1px dashed var(--border); padding-top: 8px">
          <div class="muted" style="font-size: 11px; margin-bottom: 6px">复制对应话术到 IDE 窗口（只需连一次）：</div>
          <div v-for="g in joinGuides" :key="g.seat" class="guide-item">
            <div class="row" style="justify-content: space-between">
              <span style="font-size: 12px"><strong>{{ g.seat }} 席</strong> · {{ g.display_name }}</span>
              <button class="btn" style="padding: 2px 8px; font-size: 11px" @click="copyText(g.prompt, `${g.seat} 席上线指令`)">
                复制
              </button>
            </div>
            <div class="muted" style="font-size: 11px">{{ g.role_hint }}</div>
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
        <div v-if="!threads.length" class="muted" style="font-size: 12px">暂无任务，在右侧输入框发话即可自动发起。</div>
        <div style="max-height: 280px; overflow-y: auto">
          <div
            v-for="th in threads"
            :key="th.thread_id"
            class="thread-item"
            :class="{ selected: selectedThreadId === th.thread_id }"
            @click="selectedThreadId = selectedThreadId === th.thread_id ? null : th.thread_id"
          >
            <div class="row" style="justify-content: space-between; gap: 4px">
              <span class="badge" :class="th.status === 'ACTIVE' ? 'warn' : th.status === 'DONE' ? 'ok' : ''">
                {{ kindLabel[th.kind] || th.kind }} · {{ th.status === "ACTIVE" ? (phaseLabel[th.phase] || th.phase) : (th.status === "DONE" ? "已完成" : "已结束") }}
              </span>
              <button
                v-if="th.status === 'ACTIVE'"
                class="btn"
                style="padding: 1px 6px; font-size: 11px; color: var(--danger)"
                @click.stop="cancelThread(th.thread_id)"
              >
                结束
              </button>
            </div>
            <div style="font-size: 12px; margin-top: 4px">{{ th.topic }}</div>
            <div class="muted" style="font-size: 11px; margin-top: 2px">
              参与: {{ th.participants.join("/") }}
              <span v-if="th.host_seat && th.kind !== 'QA'"> ｜ 主持: {{ th.host_seat }}</span>
            </div>
          </div>
        </div>
      </div>
    </aside>

    <!-- 右栏：群聊主时间线 + 底部总控输入框 -->
    <section class="card chat-main">
      <div class="chat-header row" style="justify-content: space-between">
        <div>
          <strong style="font-size: 15px">
            {{ selectedThreadId ? "任务线程对话（追问模式）" : "主聊天室 · 持续心跳待命" }}
          </strong>
          <div class="muted" style="font-size: 12px">
            {{
              selectedThreadId
                ? "当前发送消息会作为该任务的追问继续推动讨论，点左侧「回主群聊」可发起新任务。"
                : "你发话派活 → AI 各自独立完成并讨论收敛 → 结论发回群聊 → 自动回到待命状态。"
            }}
          </div>
        </div>
        <button class="btn" style="font-size: 12px" @click="loadState(true)">刷新</button>
      </div>

      <div ref="listEl" class="chat-messages">
        <div v-if="!visibleMessages.length" class="muted" style="text-align: center; padding: 48px 16px">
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
            <div class="msg-meta">我 · {{ formatTime(msg.created_at) }}</div>
            <div style="white-space: pre-wrap">{{ msg.content }}</div>
          </div>
          <div v-else class="msg-bubble ai" :class="{ conclusion: msg.msg_type === 'CONCLUSION', private: msg.visibility === 'PRIVATE' }">
            <div class="row" style="justify-content: space-between; margin-bottom: 4px">
              <div class="row" style="gap: 6px">
                <span class="badge">{{ msg.sender_seat }}</span>
                <strong style="font-size: 13px">{{ msg.sender_name || msg.sender_seat }}</strong>
                <span v-if="msg.msg_type === 'CONCLUSION'" class="badge ok">最终结论</span>
                <span v-else-if="msg.msg_type === 'REVIEW_FINDING'" class="badge warn">独立审查</span>
                <span v-else-if="msg.visibility === 'PRIVATE'" class="badge">待揭晓</span>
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
          <button class="filter-pill" :class="{ active: sendMode === 'auto' }" @click="sendMode = 'auto'">自动识别</button>
          <button class="filter-pill" :class="{ active: sendMode === 'qa' }" @click="sendMode = 'qa'">自由问答</button>
          <button class="filter-pill" :class="{ active: sendMode === 'discuss' }" @click="sendMode = 'discuss'">讨论方案</button>
          <button class="filter-pill" :class="{ active: sendMode === 'review' }" @click="sendMode = 'review'">独立审查</button>

          <select
            v-if="sendMode === 'discuss' || sendMode === 'review'"
            v-model="hostSeat"
            style="width: auto; padding: 3px 8px; font-size: 12px"
          >
            <option value="">主持人: 自动</option>
            <option v-for="m in members" :key="m.seat" :value="m.seat">主持人: {{ m.seat }} 席</option>
          </select>

          <input
            v-if="sendMode === 'review'"
            v-model="targetPath"
            placeholder="可选：审查文件/目录路径"
            style="width: 190px; padding: 4px 8px; font-size: 12px"
          />

          <span v-if="targetSeats.length" class="badge" style="cursor: pointer" @click="targetSeats = []">
            仅发给: {{ targetSeats.join(", ") }} ×
          </span>
        </div>

        <div class="row" style="gap: 8px; align-items: flex-end">
          <textarea
            v-model="inputText"
            rows="2"
            data-testid="chat-input"
            :placeholder="selectedThreadId ? '输入追问内容（Enter 发送，Shift+Enter 换行）' : '发话推动进展：例如「你们审核一下 xxx 代码」或「A 你作为主持人商量一个 xxx 方案出来」'"
            style="flex: 1; resize: vertical; min-height: 46px"
            @keydown="onInputKeydown"
          ></textarea>
          <button class="btn primary" data-testid="chat-send-btn" :disabled="sending || !inputText.trim()" @click="sendMessage" style="height: 46px; padding: 0 18px">
            {{ sending ? "发送中..." : "发送" }}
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

        <p v-if="errorMsg" class="muted" style="color: var(--danger); margin: 6px 0 0">{{ errorMsg }}</p>
      </div>
    </section>
  </div>
</template>
