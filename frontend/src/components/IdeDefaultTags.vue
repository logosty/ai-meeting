<script setup lang="ts">
import { computed, onMounted, ref } from "vue";

interface IdeTagItem {
  ide_name: string;
  tags: string[];
  updated_at: string;
}

interface TagGroup {
  group: string;
  tags: string[];
}

const props = defineProps<{
  api: <T = any>(path: string, init?: RequestInit) => Promise<T>;
  askConfirm: (title: string, impact: string, fn: () => Promise<void>) => void;
  showToast: (msg: string) => void;
}>();

const QUICK_IDE_NAMES = ["Antigravity", "Codex", "TraeCode", "Kiro"] as const;
const MAX_IDE_NAME_LENGTH = 40;

const items = ref<IdeTagItem[]>([]);
const tagGroups = ref<TagGroup[]>([]);
const maxTags = ref(6);
const maxTagLength = ref(12);
const loading = ref(false);
const loadError = ref("");

const ideName = ref("");
const selectedTags = ref<string[]>([]);
const customTagInput = ref("");
const errorMsg = ref("");
const saving = ref(false);

const tagToGroup = computed(() => {
  const map = new Map<string, string[]>();
  for (const g of tagGroups.value) {
    for (const tag of g.tags) {
      map.set(tag, g.tags);
    }
  }
  return map;
});

function formatTime(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

async function loadTags() {
  loading.value = true;
  loadError.value = "";
  try {
    const data = await props.api<{
      items?: IdeTagItem[];
      tag_groups?: TagGroup[];
      max_tags?: number;
      max_tag_length?: number;
    }>("/api/v1/chat/ide-tags");
    items.value = Array.isArray(data.items) ? data.items : [];
    tagGroups.value = Array.isArray(data.tag_groups) ? data.tag_groups : [];
    if (typeof data.max_tags === "number" && Number.isFinite(data.max_tags) && data.max_tags > 0) {
      maxTags.value = Math.floor(data.max_tags);
    }
    if (
      typeof data.max_tag_length === "number" &&
      Number.isFinite(data.max_tag_length) &&
      data.max_tag_length > 0
    ) {
      maxTagLength.value = Math.floor(data.max_tag_length);
    }
  } catch (e: any) {
    loadError.value = e.message || "加载 IDE 默认标签失败";
  } finally {
    loading.value = false;
  }
}

function togglePresetTag(tag: string) {
  errorMsg.value = "";
  const idx = selectedTags.value.indexOf(tag);
  if (idx >= 0) {
    selectedTags.value.splice(idx, 1);
    return;
  }
  const groupTags = tagToGroup.value.get(tag);
  const next = groupTags ? selectedTags.value.filter((t) => !groupTags.includes(t)) : [...selectedTags.value];
  if (next.length >= maxTags.value) {
    errorMsg.value = `最多可设置 ${maxTags.value} 个标签`;
    return;
  }
  next.push(tag);
  selectedTags.value = next;
}

function addCustomTag() {
  errorMsg.value = "";
  const cleaned = customTagInput.value.trim();
  if (!cleaned) return;
  if (Array.from(cleaned).length > maxTagLength.value) {
    errorMsg.value = `单个标签最多 ${maxTagLength.value} 个字符`;
    return;
  }
  if (selectedTags.value.includes(cleaned)) {
    customTagInput.value = "";
    return;
  }
  const groupTags = tagToGroup.value.get(cleaned);
  const next = groupTags ? selectedTags.value.filter((t) => !groupTags.includes(t)) : [...selectedTags.value];
  if (next.length >= maxTags.value) {
    errorMsg.value = `最多可设置 ${maxTags.value} 个标签`;
    return;
  }
  next.push(cleaned);
  selectedTags.value = next;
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
  errorMsg.value = "";
  selectedTags.value = selectedTags.value.filter((t) => t !== tag);
}

function clearForm() {
  ideName.value = "";
  selectedTags.value = [];
  customTagInput.value = "";
  errorMsg.value = "";
}

async function saveIdeTags() {
  if (saving.value) return;
  const name = ideName.value.trim();
  if (!name) {
    errorMsg.value = "请输入 IDE 名称";
    return;
  }
  if (Array.from(name).length > MAX_IDE_NAME_LENGTH) {
    errorMsg.value = `IDE 名称最多 ${MAX_IDE_NAME_LENGTH} 个字符`;
    return;
  }
  saving.value = true;
  errorMsg.value = "";
  try {
    const res = await props.api<{ ide_name?: string; tags?: string[] }>(
      `/api/v1/chat/ide-tags/${encodeURIComponent(name)}`,
      { method: "PUT", body: JSON.stringify({ tags: [...selectedTags.value] }) }
    );
    const savedName = res?.ide_name || name;
    await loadTags();
    props.showToast(selectedTags.value.length ? `已保存 ${savedName} 默认标签` : `已清空 ${savedName} 默认标签`);
  } catch (e: any) {
    errorMsg.value = e.message || "保存默认标签失败";
  } finally {
    saving.value = false;
  }
}

function editItem(item: IdeTagItem) {
  ideName.value = item.ide_name;
  selectedTags.value = [...item.tags];
  customTagInput.value = "";
  errorMsg.value = "";
}

function confirmDeleteItem(item: IdeTagItem) {
  props.askConfirm(
    `确认删除 ${item.ide_name} 的默认标签？`,
    `删除后 ${item.ide_name} 客户端将不再自动继承默认标签（不影响频道席位已手动设置的标签）。`,
    () => deleteItem(item.ide_name)
  );
}

async function deleteItem(name: string) {
  try {
    await props.api(`/api/v1/chat/ide-tags/${encodeURIComponent(name)}`, { method: "DELETE" });
    await loadTags();
    props.showToast(`已删除 ${name} 默认标签`);
    if (ideName.value.trim().toLowerCase() === name.toLowerCase()) {
      clearForm();
    }
  } catch (e: any) {
    errorMsg.value = e.message || "删除默认标签失败";
  }
}

onMounted(loadTags);
</script>

<template>
  <div data-testid="ide-default-tags-panel">
    <section class="card">
      <h3 style="margin: 0 0 6px">IDE 默认标签</h3>
      <p class="muted" style="font-size: 12px; margin: 0">
        按客户端 <code>display_name</code>（含 <code>IDE-别名</code> 前缀）大小写不敏感匹配；若与频道席位已设置的预设标签存在同组互斥或超出上限，一律以席位预设为准。修改后现有在线会话实时刷新。
      </p>
    </section>

    <div class="grid-2">
      <!-- 左侧：编辑表单 -->
      <section class="card">
        <div class="row" style="justify-content: space-between; margin-bottom: 10px">
          <h4 style="margin: 0">编辑默认标签</h4>
          <span class="muted" style="font-size: 11px">最多 {{ maxTags }} 个标签，每个 ≤{{ maxTagLength }} 字</span>
        </div>

        <label class="muted" style="font-size: 12px">IDE 名称（按 display_name 前缀匹配）</label>
        <input
          v-model="ideName"
          :maxlength="MAX_IDE_NAME_LENGTH"
          data-testid="ide-name-input"
          placeholder="如 Antigravity、Codex、TraeCode"
          style="margin-top: 4px"
        />
        <div class="row" style="gap: 6px; flex-wrap: wrap; margin-top: 6px">
          <button
            v-for="ide in QUICK_IDE_NAMES"
            :key="ide"
            type="button"
            class="filter-pill"
            :class="{ active: ideName === ide }"
            :data-testid="`quick-ide-${ide}`"
            @click="ideName = ide"
          >
            {{ ide }}
          </button>
        </div>

        <div style="margin-top: 12px">
          <div class="muted" style="font-size: 12px; margin-bottom: 6px">预设分组标签（同组内点击自动互斥替换）</div>
          <div
            v-for="group in tagGroups"
            :key="group.group"
            style="display: flex; align-items: flex-start; gap: 8px; margin-bottom: 8px"
          >
            <span class="muted" style="font-size: 12px; font-weight: 600; line-height: 26px; flex-shrink: 0; min-width: 28px">
              {{ group.group }}
            </span>
            <div class="row" style="gap: 6px; flex: 1; min-width: 0; flex-wrap: wrap">
              <button
                v-for="tag in group.tags"
                :key="tag"
                type="button"
                class="filter-pill"
                :class="{ active: selectedTags.includes(tag) }"
                :disabled="saving"
                :data-testid="`preset-tag-${tag}`"
                @click="togglePresetTag(tag)"
              >
                {{ tag }}
              </button>
            </div>
          </div>
          <div v-if="!tagGroups.length" class="muted" style="font-size: 12px">暂无可选预设分组标签。</div>
        </div>

        <div class="muted" style="font-size: 12px; margin: 12px 0 6px">自定义标签</div>
        <div class="row" style="gap: 6px">
          <input
            v-model="customTagInput"
            :maxlength="maxTagLength"
            :disabled="saving"
            data-testid="custom-tag-input"
            placeholder="输入自定义标签，回车添加"
            style="flex: 1; min-width: 0; padding: 6px 8px; font-size: 12px"
            @keydown="onCustomTagKeydown"
          />
          <button
            type="button"
            class="btn"
            style="padding: 6px 10px; font-size: 12px; flex-shrink: 0"
            data-testid="add-custom-tag-btn"
            :disabled="saving || !customTagInput.trim()"
            @click="addCustomTag"
          >
            添加
          </button>
        </div>

        <div class="muted" style="font-size: 12px; margin: 12px 0 6px">
          已选标签（{{ selectedTags.length }}/{{ maxTags }}，点击芯片移除）
        </div>
        <div
          class="row"
          style="gap: 6px; flex-wrap: wrap; min-height: 36px; align-items: center; padding: 8px; border: 1px dashed var(--border); border-radius: 8px; background: #f8fafc"
        >
          <span v-if="!selectedTags.length" class="muted" style="font-size: 12px">
            未选择标签（保存空标签将删除该 IDE 的默认配置）
          </span>
          <button
            v-for="tag in selectedTags"
            :key="tag"
            type="button"
            class="filter-pill active"
            style="cursor: pointer"
            :disabled="saving"
            title="点击移除"
            @click="removeDraftTag(tag)"
          >
            {{ tag }} ×
          </button>
        </div>

        <div class="row" style="gap: 8px; margin-top: 12px">
          <button
            type="button"
            class="btn primary"
            data-testid="save-ide-tags-btn"
            :disabled="saving"
            @click="saveIdeTags"
          >
            {{ saving ? "保存中..." : "保存默认标签" }}
          </button>
          <button
            type="button"
            class="btn"
            data-testid="clear-ide-tags-btn"
            :disabled="saving"
            @click="clearForm"
          >
            清空表单
          </button>
        </div>
        <p v-if="errorMsg" class="muted" style="color: var(--danger); font-size: 12px; margin: 8px 0 0">
          {{ errorMsg }}
        </p>
      </section>

      <!-- 右侧：已配置列表 -->
      <section class="card">
        <div class="row" style="justify-content: space-between; margin-bottom: 8px">
          <h4 style="margin: 0">已配置的 IDE 默认标签（{{ items.length }}）</h4>
          <button class="btn" style="padding: 2px 8px; font-size: 12px" :disabled="loading" @click="loadTags">
            {{ loading ? "刷新中..." : "刷新" }}
          </button>
        </div>

        <p v-if="loadError" class="muted" style="color: var(--danger); font-size: 12px; margin: 0 0 8px">
          {{ loadError }}
        </p>
        <p v-if="!items.length && !loadError" class="muted" style="font-size: 12px">
          暂无 IDE 默认标签配置。在左侧填写 IDE 名称并选择标签后保存即可。
        </p>

        <div v-for="item in items" :key="item.ide_name" class="timeline-item" data-testid="ide-tag-item">
          <div class="row" style="justify-content: space-between; gap: 8px">
            <strong style="font-size: 13px">{{ item.ide_name }}</strong>
            <div class="row" style="gap: 6px">
              <button class="btn" style="padding: 2px 8px; font-size: 12px" @click="editItem(item)">编辑</button>
              <button class="btn danger" style="padding: 2px 8px; font-size: 12px" @click="confirmDeleteItem(item)">
                删除
              </button>
            </div>
          </div>
          <div class="row" style="gap: 4px; flex-wrap: wrap; margin-top: 6px">
            <span v-if="!item.tags.length" class="muted" style="font-size: 12px">无标签</span>
            <span v-for="tag in item.tags" :key="tag" class="badge">{{ tag }}</span>
          </div>
          <div class="muted" style="font-size: 11px; margin-top: 4px">更新时间：{{ formatTime(item.updated_at) }}</div>
        </div>
      </section>
    </div>
  </div>
</template>
