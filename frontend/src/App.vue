<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import { renderSafeMarkdown } from "./safeMarkdown";

interface SeatSummary {
  seat: string;
  role: string;
  state: string;
}

interface RoomSummary {
  room_id: string;
  code: string;
  topic: string;
  mode: string;
  template: string;
  status: string;
  phase: string;
  outcome: string | null;
  version: number;
  remaining_budget_sec: number;
  block_reason: string;
  updated_at: string;
  seats: SeatSummary[];
}

interface EventItem {
  seq: number;
  type: string;
  actor: string;
  target_seat?: string | null;
  reply_to?: number | null;
  content: Record<string, unknown>;
  created_at: string;
}

const authed = ref(false);
const tokenInput = ref("");
const authError = ref("");
const wsStatus = ref<"connected" | "disconnected">("disconnected");
const rooms = ref<RoomSummary[]>([]);
const selectedRoomId = ref<string | null>(null);
const detail = ref<Record<string, any> | null>(null);
const events = ref<EventItem[]>([]);
const lastSeq = ref(0);
const actionError = ref("");
const showWizard = ref(false);
const wizardPrompts = ref<Record<string, string> | null>(null);
const wizardForm = ref({
  code: "1001",
  topic: "",
  mode: "discuss",
  template: "general",
  seatCount: 2,
});

const noteText = ref("");
const reviseText = ref("");
const policyRefInput = ref("");
const decideReason = ref("");

const confirmDialog = ref<{
  title: string;
  impact: string;
  onConfirm: () => Promise<void>;
} | null>(null);

let ws: WebSocket | null = null;
let reconnectTimer: number | null = null;

function uuidReq(): string {
  return "ui-" + Math.random().toString(36).slice(2) + "-" + Date.now();
}

async function api<T = any>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
    ...init,
  });
  if (res.status === 401) {
    authed.value = false;
    throw new Error("未认证或登录已失效");
  }
  const data = await res.json();
  if (!res.ok) {
    const msg = data?.detail?.message || data?.detail || "请求失败";
    throw new Error(msg);
  }
  return data;
}

async function checkAuth() {
  try {
    await api("/api/v1/auth/me");
    authed.value = true;
    await refreshRooms();
    connectWs();
  } catch {
    authed.value = false;
  }
}

async function doLogin() {
  authError.value = "";
  try {
    await api("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify({ token: tokenInput.value }),
    });
    tokenInput.value = "";
    authed.value = true;
    await refreshRooms();
    connectWs();
  } catch (e: any) {
    authError.value = e.message || "登录失败";
  }
}

async function doLogout() {
  await fetch("/api/v1/auth/logout", { method: "POST", credentials: "same-origin" });
  authed.value = false;
  ws?.close();
}

async function refreshRooms() {
  const data = await api<{ rooms: RoomSummary[] }>("/api/v1/rooms");
  rooms.value = data.rooms;
}

async function openRoom(roomId: string) {
  selectedRoomId.value = roomId;
  actionError.value = "";
  const data = await api<{ room: Record<string, any> }>(`/api/v1/rooms/${roomId}`);
  detail.value = data.room;
  const evResp = await api<{ events: EventItem[] }>(`/api/v1/rooms/${roomId}/events?after_seq=0&limit=200`);
  events.value = evResp.events;
  lastSeq.value = evResp.events.length ? evResp.events[evResp.events.length - 1].seq : 0;
}

async function syncIncrementalEvents(roomId: string) {
  const evResp = await api<{ events: EventItem[] }>(
    `/api/v1/rooms/${roomId}/events?after_seq=${lastSeq.value}&limit=200`
  );
  if (evResp.events.length > 0) {
    const known = new Set(events.value.map((e) => e.seq));
    for (const ev of evResp.events) {
      if (!known.has(ev.seq)) {
        events.value.push(ev);
      }
    }
    events.value.sort((a, b) => a.seq - b.seq);
    lastSeq.value = events.value[events.value.length - 1].seq;
  }
  const d = await api<{ room: Record<string, any> }>(`/api/v1/rooms/${roomId}`);
  detail.value = d.room;
}

function connectWs() {
  if (!authed.value) return;
  ws?.close();
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(`${proto}//${location.host}/ws`);
  ws.onopen = () => {
    wsStatus.value = "connected";
    if (selectedRoomId.value) {
      syncIncrementalEvents(selectedRoomId.value).catch(() => {});
    }
  };
  ws.onmessage = async (evt) => {
    try {
      const msg = JSON.parse(evt.data);
      if (msg.type === "seq_update") {
        await refreshRooms();
        if (selectedRoomId.value === msg.room_id) {
          await syncIncrementalEvents(msg.room_id);
        }
      }
    } catch {
      // ignore malformed message
    }
  };
  ws.onclose = () => {
    wsStatus.value = "disconnected";
    if (authed.value) {
      reconnectTimer = window.setTimeout(connectWs, 1200);
    }
  };
}

async function createRoomWizard() {
  actionError.value = "";
  const seats = [
    { seat: "A", role: "host" },
    { seat: "B", role: "architect" },
  ];
  if (wizardForm.value.seatCount >= 3) seats.push({ seat: "C", role: "business_reviewer" });
  if (wizardForm.value.seatCount >= 4) seats.push({ seat: "D", role: "arbiter" });
  try {
    const res = await api<{ room_id: string; prompts: Record<string, string> }>("/api/v1/rooms", {
      method: "POST",
      body: JSON.stringify({
        code: wizardForm.value.code,
        topic: wizardForm.value.topic,
        mode: wizardForm.value.mode,
        template: wizardForm.value.template,
        seats,
      }),
    });
    wizardPrompts.value = res.prompts;
    await refreshRooms();
    await openRoom(res.room_id);
  } catch (e: any) {
    actionError.value = e.message;
  }
}

async function runAction(action: string, payload: Record<string, unknown> = {}) {
  if (!detail.value) return;
  actionError.value = "";
  try {
    await api(`/api/v1/rooms/${detail.value.room_id}/actions`, {
      method: "POST",
      body: JSON.stringify({
        request_id: uuidReq(),
        action,
        expected_version: detail.value.version,
        payload,
      }),
    });
    await refreshRooms();
    await syncIncrementalEvents(detail.value.room_id);
  } catch (e: any) {
    actionError.value = e.message;
  }
}

function askConfirm(title: string, impact: string, fn: () => Promise<void>) {
  confirmDialog.value = { title, impact, onConfirm: fn };
}

async function executeConfirm() {
  if (!confirmDialog.value) return;
  const fn = confirmDialog.value.onConfirm;
  confirmDialog.value = null;
  await fn();
}

async function deleteSelectedRoom() {
  if (!detail.value) return;
  const rid = detail.value.room_id;
  await api(`/api/v1/rooms/${rid}`, { method: "DELETE" });
  selectedRoomId.value = null;
  detail.value = null;
  events.value = [];
  await refreshRooms();
}

const reportHtml = computed(() => {
  return renderSafeMarkdown(detail.value?.report?.rendered_md || "");
});

const proposalDiffText = computed(() => {
  const props = detail.value?.proposals || [];
  if (props.length < 2) return "";
  const prev = props[props.length - 2];
  const curr = props[props.length - 1];
  return `v${prev.proposal_rev}: ${prev.body?.text || ""}\n--- 变更为 ---\nv${curr.proposal_rev}: ${curr.body?.text || ""}`;
});

onMounted(checkAuth);
onUnmounted(() => {
  ws?.close();
  if (reconnectTimer) clearTimeout(reconnectTimer);
});
</script>

<template>
  <div>
    <header class="topbar">
      <div class="brand">
        <span>AI Meeting 协作控制面板</span>
        <span v-if="authed" class="badge" :class="wsStatus === 'connected' ? 'ok' : 'warn'">
          {{ wsStatus === "connected" ? "实时连接中" : "已断开（重连中）" }}
        </span>
      </div>
      <div v-if="authed" class="row">
        <button class="btn" @click="refreshRooms">刷新列表</button>
        <button class="btn primary" @click="showWizard = !showWizard">新建会议向导</button>
        <button class="btn" @click="doLogout">退出管理</button>
      </div>
    </header>

    <main class="container">
      <!-- 登录卡片 -->
      <section v-if="!authed" class="card" style="max-width: 460px; margin: 60px auto">
        <h2>本机管理认证</h2>
        <p class="muted">请输入管理密码（默认 <code>0827</code>，可通过 <code>ai-meeting token</code> 查看）。</p>
        <div class="row" style="margin-top: 12px">
          <input v-model="tokenInput" type="password" placeholder="输入管理密码（默认 0827）" data-testid="token-input" @keyup.enter="doLogin" />
          <button class="btn primary" data-testid="login-btn" @click="doLogin">登录面板</button>
        </div>
        <p v-if="authError" class="muted" style="color: var(--danger); margin-top: 8px">{{ authError }}</p>
      </section>

      <template v-else>
        <!-- 新建会议向导 -->
        <section v-if="showWizard" class="card">
          <h3>新建会议向导</h3>
          <div class="row" style="margin-top: 8px">
            <div style="flex: 1; min-width: 120px">
              <label class="muted">会议短号</label>
              <input v-model="wizardForm.code" placeholder="如 1001" />
            </div>
            <div style="flex: 3; min-width: 220px">
              <label class="muted">会议议题</label>
              <input v-model="wizardForm.topic" placeholder="输入讨论或审查目标" />
            </div>
            <div style="flex: 1; min-width: 120px">
              <label class="muted">模式</label>
              <select v-model="wizardForm.mode">
                <option value="discuss">仅讨论 (discuss)</option>
                <option value="review">代码审查 (review)</option>
                <option value="pipeline">讨论后实施 (pipeline)</option>
              </select>
            </div>
            <div style="flex: 1; min-width: 100px">
              <label class="muted">席位数</label>
              <select v-model.number="wizardForm.seatCount">
                <option :value="2">2 席</option>
                <option :value="3">3 席</option>
                <option :value="4">4 席</option>
              </select>
            </div>
          </div>
          <div class="row" style="margin-top: 10px">
            <button class="btn primary" @click="createRoomWizard">创建并生成逐席指令</button>
          </div>
          <div v-if="wizardPrompts" style="margin-top: 12px">
            <p class="muted">请将以下指令分别粘贴到对应 IDE 聊天窗口：</p>
            <div v-for="(txt, seat) in wizardPrompts" :key="seat" class="timeline-item">
              <strong>{{ seat }} 席：</strong>{{ txt }}
            </div>
          </div>
        </section>

        <!-- 会议列表 -->
        <section class="card">
          <h3>会议列表（{{ rooms.length }}）</h3>
          <p v-if="!rooms.length" class="muted">当前暂无会议，可在任意 IDE 窗口发起或点击「新建会议向导」。</p>
          <div v-for="r in rooms" :key="r.room_id" class="timeline-item" style="cursor: pointer" @click="openRoom(r.room_id)">
            <div class="row" style="justify-content: space-between">
              <div>
                <strong>#{{ r.code }} · {{ r.topic }}</strong>
                <span class="badge" style="margin-left: 8px">{{ r.mode }}</span>
                <span class="badge" :class="r.status === 'CLOSED' ? 'ok' : r.status === 'NEEDS_USER' ? 'warn' : ''">
                  {{ r.status }} / {{ r.phase }}
                </span>
              </div>
              <span class="muted">剩余 {{ Math.floor(r.remaining_budget_sec / 60) }} 分 · {{ r.block_reason }}</span>
            </div>
            <div class="row muted" style="margin-top: 4px">
              <span v-for="s in r.seats" :key="s.seat">{{ s.seat }}({{ s.role }}): {{ s.state }}</span>
            </div>
          </div>
        </section>

        <!-- 会议详情页 -->
        <section v-if="detail" class="card" data-testid="room-detail">
          <div class="row" style="justify-content: space-between; border-bottom: 1px solid var(--border); padding-bottom: 10px; margin-bottom: 12px">
            <div>
              <h2 style="margin: 0">#{{ detail.code }} · {{ detail.topic }}</h2>
              <div class="muted">
                状态：<strong>{{ detail.status }}</strong> ｜ 阶段：<strong>{{ detail.phase }}</strong> ｜
                topic_rev={{ detail.topic_rev }} ｜ 投票轮次={{ detail.vote_round }} ｜ 审查轮次={{ detail.review_round }} ｜
                阻塞说明：{{ detail.block_reason }}
              </div>
            </div>
            <div class="row">
              <button class="btn" @click="runAction('pause', { reason: '面板暂停' })">暂停</button>
              <button class="btn primary" @click="runAction('resume', { reason: '面板恢复' })">继续</button>
              <button
                class="btn danger"
                @click="askConfirm('确认终止会议？', '终止后将停止所有未完成任务、释放目录写锁并生成当前阶段报告。', () => runAction('stop', { reason: '用户在面板终止' }))"
              >
                终止会议
              </button>
              <button
                v-if="detail.status === 'CLOSED'"
                class="btn danger"
                @click="askConfirm('确认彻底删除终态会议？', '将清除该会议的事件正文、凭据摘要、报告与本地快照副本。', deleteSelectedRoom)"
              >
                删除终态数据
              </button>
            </div>
          </div>

          <p v-if="actionError" class="badge danger" style="margin-bottom: 10px">{{ actionError }}</p>

          <div class="grid-2">
            <!-- 左栏：时间线 + 报告 -->
            <div>
              <h3>公开时间线（按 seq 排序，共 {{ events.length }} 条）</h3>
              <div style="max-height: 360px; overflow-y: auto; padding-right: 4px">
                <div v-for="ev in events" :key="ev.seq" class="timeline-item" data-testid="timeline-event">
                  <div class="muted">#{{ ev.seq }} · {{ ev.type }} · 操作者 {{ ev.actor }}</div>
                  <div style="font-size: 13px">{{ JSON.stringify(ev.content) }}</div>
                </div>
              </div>

              <div v-if="proposalDiffText" class="card" style="margin-top: 12px; background: #f8fafc">
                <h4>候选方案版本差异</h4>
                <pre style="white-space: pre-wrap; margin: 0; font-size: 12px">{{ proposalDiffText }}</pre>
              </div>

              <div class="card" style="margin-top: 12px">
                <div class="row" style="justify-content: space-between">
                  <h4 style="margin: 0">会议报告</h4>
                  <a v-if="detail.report" class="btn" :href="`/api/v1/rooms/${detail.room_id}/report.md`" target="_blank">导出 Markdown</a>
                </div>
                <div class="md-body" v-html="reportHtml"></div>
              </div>
            </div>

            <!-- 右栏：成员、人工干预、表决与审查 -->
            <div>
              <h4>参会席位</h4>
              <div v-for="m in detail.members" :key="m.seat" class="timeline-item">
                <div class="row" style="justify-content: space-between">
                  <strong>{{ m.seat }} 席（{{ m.role }}）</strong>
                  <span class="badge">{{ m.state }}</span>
                </div>
                <p v-if="m.offline_hint" class="muted" style="color: var(--warn); margin: 4px 0">{{ m.offline_hint }}</p>
                <button
                  v-if="detail.status !== 'CLOSED'"
                  class="btn"
                  style="margin-top: 4px"
                  @click="askConfirm(`确认更换 ${m.seat} 席？`, `将撤销 ${m.seat} 席既有会话凭据并递增 roster_rev，受影响阶段需重新就绪。`, () => runAction('replace_seat', { seat: m.seat }))"
                >
                  批准换席
                </button>
              </div>

              <h4>人工插话与目标修订</h4>
              <div class="card">
                <label class="muted">普通插话（不使旧票失效）</label>
                <div class="row" style="margin: 4px 0 10px">
                  <input v-model="noteText" placeholder="补充公开背景信息" data-testid="note-input" />
                  <button class="btn" data-testid="note-btn" @click="runAction('note', { text: noteText }); noteText = ''">发送说明</button>
                </div>

                <label class="muted">修订议题/约束（topic_rev+1，使旧票失效）</label>
                <div class="row" style="margin: 4px 0 10px">
                  <input v-model="reviseText" placeholder="输入修订后的新议题" data-testid="revise-input" />
                  <button class="btn warn" data-testid="revise-btn" @click="runAction('revise_topic', { topic: reviseText }); reviseText = ''">修订目标</button>
                </div>

                <label class="muted">批准项目写入授权（输入策略 ID）</label>
                <div class="row" style="margin: 4px 0 10px">
                  <input v-model="policyRefInput" placeholder="如 demo-signin" />
                  <button
                    class="btn primary"
                    @click="askConfirm('确认批准写入授权？', `将允许策略 ${policyRefInput} 指定的开发者按约定路径修改本地工作区。`, () => runAction('authorize', { work_policy_ref: policyRefInput, enter_implement_now: true }))"
                  >
                    批准写入
                  </button>
                </div>

                <label class="muted">人工裁决记录</label>
                <div class="row" style="margin-top: 4px">
                  <input v-model="decideReason" placeholder="裁决意见" />
                  <button class="btn" @click="runAction('decide', { decision: 'USER_DECISION', reason: decideReason }); decideReason = ''">记录裁决</button>
                </div>
              </div>

              <div v-if="detail.ballots?.length" class="card">
                <h4>已公开表决</h4>
                <div v-for="(b, idx) in detail.ballots" :key="idx" class="muted">
                  第{{ b.vote_round }}轮 {{ b.seat }}：<strong>{{ b.choice }}</strong> - {{ b.reason }}
                </div>
              </div>

              <div v-if="detail.issues?.length" class="card">
                <h4>审查与讨论问题（{{ detail.issues.length }}）</h4>
                <div v-for="iss in detail.issues" :key="iss.issue_id" class="muted">
                  [{{ iss.issue_id }}][{{ iss.priority }}][{{ iss.state }}] {{ iss.impact }}
                </div>
              </div>
            </div>
          </div>
        </section>
      </template>
    </main>

    <!-- 高危操作二次确认弹窗 -->
    <div v-if="confirmDialog" class="modal-mask">
      <div class="modal-box" data-testid="confirm-modal">
        <h3>{{ confirmDialog.title }}</h3>
        <p class="muted">{{ confirmDialog.impact }}</p>
        <div class="row" style="justify-content: flex-end; margin-top: 16px">
          <button class="btn" @click="confirmDialog = null">取消</button>
          <button class="btn danger" data-testid="confirm-ok-btn" @click="executeConfirm">确认执行</button>
        </div>
      </div>
    </div>
  </div>
</template>
