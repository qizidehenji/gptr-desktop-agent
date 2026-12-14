<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from "vue";
import { api, normalizeBaseUrl, TaskStream } from "./api";
import NewTaskForm from "./components/NewTaskForm.vue";
import TaskDetail from "./components/TaskDetail.vue";
import TaskList from "./components/TaskList.vue";
import type { HistoryEntry, NewTaskPayload, StoredReport, Task, TaskEvent } from "./types";
import {
  deleteHistory as removeLocalHistory,
  formatTime,
  initDb,
  isTauri,
  loadHistory,
  notifyTaskFinished,
  saveHistory,
  saveTextFile,
  slugify,
} from "./utils";

const baseUrl = ref(localStorage.getItem("gptr.baseUrl") || "http://127.0.0.1:8000");
const editBase = ref(baseUrl.value);
const online = ref(false);
const connecting = ref(false);
const tasks = ref<Task[]>([]);
const selectedTaskId = ref<string | null>(null);
const selectedTask = ref<Task | null>(null);
const report = ref<StoredReport | null>(null);
const events = ref<TaskEvent[]>([]);
const history = ref<HistoryEntry[]>([]);
const offlineHistoryId = ref<string | null>(null);
const submitting = ref(false);
const streamOnline = ref(false);
const formKey = ref(0);
const alertMsg = ref("");
const toast = ref("");

let stream: TaskStream | null = null;
let pollTimer: number | null = null;
let toastTimer: number | null = null;
const notified = new Set<string>();

function showToast(message: string) {
  toast.value = message;
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => (toast.value = ""), 3500);
}

function isTerminal(status: string): boolean {
  return status === "succeeded" || status === "failed" || status === "cancelled";
}

function closeStream() {
  if (stream) {
    stream.close();
    stream = null;
  }
  streamOnline.value = false;
}

function mergeTask(task: Task) {
  const index = tasks.value.findIndex((t) => t.id === task.id);
  if (index >= 0) tasks.value[index] = { ...tasks.value[index], ...task };
  if (selectedTaskId.value === task.id && !offlineHistoryId.value) {
    selectedTask.value = { ...(selectedTask.value || task), ...task };
  }
}

function mergeEvents(incoming: TaskEvent[]) {
  const bySeq = new Map<number, TaskEvent>();
  for (const ev of events.value) bySeq.set(ev.seq, ev);
  for (const ev of incoming) bySeq.set(ev.seq, ev);
  events.value = [...bySeq.values()].sort((a, b) => a.seq - b.seq);
}

async function refreshHistory() {
  try {
    history.value = await loadHistory();
  } catch (e) {
    console.warn("加载本地历史失败", e);
  }
}

async function loadTaskDetail(id: string, options: { withEvents?: boolean } = {}) {
  try {
    const task = await api.getTask(baseUrl.value, id);
    if (selectedTaskId.value !== id) return;
    mergeTask(task);

    if (task.result_report_id && (!report.value || report.value.id !== task.result_report_id)) {
      try {
        const rep = await api.getReport(baseUrl.value, task.result_report_id);
        if (selectedTaskId.value === id) report.value = rep;
      } catch (e) {
        console.warn("加载报告失败", e);
      }
    }
    if (options.withEvents || !events.value.length) {
      const res = await api.getEvents(baseUrl.value, id, 0);
      if (selectedTaskId.value === id) mergeEvents(res.events);
    }
  } catch (e) {
    console.warn("加载任务详情失败", e);
  }
}

async function persistFinished(task: Task) {
  try {
    let rep: StoredReport | null = null;
    if (task.status === "succeeded" && task.result_report_id) {
      if (selectedTaskId.value === task.id && report.value && report.value.id === task.result_report_id) {
        rep = report.value;
      } else {
        try {
          rep = await api.getReport(baseUrl.value, task.result_report_id);
        } catch {
          rep = null;
        }
      }
    }
    const fullTask: Task = {
      ...task,
      fact_check: task.fact_check ?? (selectedTaskId.value === task.id ? selectedTask.value?.fact_check ?? null : null),
    };
    await saveHistory(fullTask, rep);
    await refreshHistory();
  } catch (e) {
    console.warn("缓存到本地失败", e);
  }
}

function announceFinished(task: Task) {
  if (notified.has(task.id)) return;
  notified.add(task.id);
  const label = task.status === "succeeded" ? "研究完成" : task.status === "failed" ? "研究失败" : "任务已取消";
  void notifyTaskFinished(`GPTR · ${label}`, task.query + (task.error ? `\n${task.error}` : ""));
  showToast(`${label}：${task.query.slice(0, 32)}`);
}

async function refreshTasks() {
  if (!online.value) return;
  try {
    const list = await api.listTasks(baseUrl.value);
    tasks.value = list;
    if (selectedTaskId.value) {
      const current = list.find((t) => t.id === selectedTaskId.value);
      if (current && selectedTask.value) {
        const previousStatus = selectedTask.value.status;
        mergeTask(current);
        if (previousStatus !== current.status && isTerminal(current.status)) {
          await onTaskFinished(current);
        }
      }
    }
  } catch {
    /* transient poll error: keep showing last known state */
  }
}

async function onTaskFinished(task: Task) {
  if (selectedTaskId.value === task.id) {
    await loadTaskDetail(task.id, { withEvents: true });
  }
  await persistFinished(task);
  announceFinished(task);
  closeStream();
}

function startStream(id: string) {
  closeStream();
  const lastSeq = events.value.length ? events.value[events.value.length - 1].seq : 0;
  stream = new TaskStream(
    id,
    baseUrl.value,
    {
      onTask: (task) => {
        if (selectedTaskId.value === task.id) mergeTask(task);
      },
      onEvent: (event) => {
        if (selectedTaskId.value !== id) return;
        mergeEvents([event]);
        if (event.type === "status") {
          const status = String(event.payload?.status || "");
          if (status === "running" || status === "queued") {
            if (selectedTask.value) {
              selectedTask.value = { ...selectedTask.value, status: status as Task["status"] };
            }
            void loadTaskDetail(id, { withEvents: true });
          } else if (isTerminal(status)) {
            closeStream();
            const terminalStatus = status as Task["status"];
            const terminalError = (event.payload?.error as string | undefined) ?? null;
            void (async () => {
              // The server appends the terminal event before flipping the task
              // row (so a terminal status implies a complete event log). Give
              // that write a beat, then re-fetch: result_report_id/cost are final.
              await new Promise((resolve) => setTimeout(resolve, 250));
              await loadTaskDetail(id, { withEvents: true });
              const base = tasks.value.find((t) => t.id === id) || selectedTask.value;
              if (base) {
                const latest: Task = {
                  ...base,
                  status: terminalStatus,
                  error: terminalError ?? base.error,
                };
                if (selectedTaskId.value === id) {
                  selectedTask.value = { ...(selectedTask.value || latest), ...latest };
                }
                await persistFinished(latest);
                announceFinished(latest);
              }
              await refreshTasks();
            })();
          }
        } else if (event.type === "stage" && selectedTask.value) {
          selectedTask.value = {
            ...selectedTask.value,
            stage: event.payload?.stage ?? null,
            progress: Number(event.payload?.progress ?? selectedTask.value.progress),
          };
        } else if (event.type === "cost" && selectedTask.value) {
          selectedTask.value = {
            ...selectedTask.value,
            cost_usd: Number(event.payload?.cost_usd ?? 0),
            step_costs: event.payload?.step_costs || {},
          };
        } else if (event.type === "fact_check" && selectedTask.value) {
          selectedTask.value = {
            ...selectedTask.value,
            fact_check: {
              summary: event.payload?.summary,
              claims: event.payload?.claims || selectedTask.value.fact_check?.claims || [],
            },
          };
        }
      },
      onConnectionChange: (connected) => {
        if (selectedTaskId.value === id) streamOnline.value = connected;
      },
    },
    lastSeq,
  );
}

async function selectTask(id: string) {
  offlineHistoryId.value = null;
  selectedTaskId.value = id;
  events.value = [];
  report.value = null;
  if (insideHistoryView.value) insideHistoryView.value = false;
  let existing = tasks.value.find((t) => t.id === id);
  if (existing) selectedTask.value = existing;
  await loadTaskDetail(id, { withEvents: true });
  existing = tasks.value.find((t) => t.id === id) || selectedTask.value || undefined;
  if (existing && isTerminal(existing.status)) {
    // finished task: no live stream needed, just ensure detail is loaded
    closeStream();
    return;
  }
  startStream(id);
}

const insideHistoryView = ref(false);

function selectHistory(entry: HistoryEntry) {
  closeStream();
  offlineHistoryId.value = entry.task_id;
  insideHistoryView.value = true;
  selectedTaskId.value = null;
  selectedTask.value = entry.task;
  report.value = entry.report;
  events.value = [];
}

async function deleteLocalHistory(taskId: string) {
  try {
    await removeLocalHistory(taskId);
    if (offlineHistoryId.value === taskId) {
      offlineHistoryId.value = null;
      selectedTask.value = null;
      report.value = null;
    }
    await refreshHistory();
  } catch (e) {
    showToast(`删除失败：${(e as Error).message}`);
  }
}

async function connect() {
  const url = normalizeBaseUrl(editBase.value);
  baseUrl.value = url;
  editBase.value = url;
  localStorage.setItem("gptr.baseUrl", url);
  connecting.value = true;
  alertMsg.value = "";
  try {
    const list = await api.listTasks(url);
    online.value = true;
    tasks.value = list;
    if (pollTimer) window.clearInterval(pollTimer);
    pollTimer = window.setInterval(() => void refreshTasks(), 4000);
    if (!selectedTaskId.value && !offlineHistoryId.value && list.length) {
      void selectTask(list[0].id);
    }
  } catch (e) {
    online.value = false;
    alertMsg.value = (e as Error).message;
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
  } finally {
    connecting.value = false;
  }
}

async function submitTask(payload: NewTaskPayload) {
  if (submitting.value) return;
  submitting.value = true;
  alertMsg.value = "";
  try {
    const task = await api.createTask(baseUrl.value, payload);
    tasks.value = [task, ...tasks.value];
    formKey.value += 1;
    await selectTask(task.id);
    showToast("任务已提交，进入队列");
  } catch (e) {
    alertMsg.value = `创建任务失败：${(e as Error).message}`;
  } finally {
    submitting.value = false;
  }
}

async function cancelSelected() {
  const task = selectedTask.value;
  if (!task || offlineHistoryId.value) return;
  try {
    const updated = await api.cancelTask(baseUrl.value, task.id);
    mergeTask(updated);
    events.value = [];
    await loadTaskDetail(task.id, { withEvents: true });
    closeStream();
    await refreshTasks();
    await persistFinished(updated);
    showToast("任务已取消");
  } catch (e) {
    showToast(`取消失败：${(e as Error).message}`);
  }
}

async function retrySelected() {
  const task = selectedTask.value;
  if (!task || offlineHistoryId.value) return;
  try {
    const updated = await api.retryTask(baseUrl.value, task.id);
    mergeTask(updated);
    await refreshTasks();
    showToast("已重新进入队列");
    await selectTask(task.id);
  } catch (e) {
    showToast(`重试失败：${(e as Error).message}`);
  }
}

function buildExportMarkdown(): string {
  const task = selectedTask.value;
  const body = report.value?.answer || "";
  const fc = task?.fact_check;
  if (!fc || !fc.claims.length) return body;
  const lines = ["", "", "## 引用校验结果（Fact-check）", ""];
  lines.push(
    `校验引用句 ${fc.summary.checked_claims} 条，支撑率 ${Math.round(fc.summary.support_rate * 100)}%，` +
      `有支撑 ${fc.summary.supported} / 部分支撑 ${fc.summary.partial} / 无支撑 ${fc.summary.unsupported} / 无法核验 ${fc.summary.unverifiable}。`,
    "",
  );
  for (const claim of fc.claims) {
    lines.push(`- [${claim.verdict}] ${claim.claim}`);
    for (const cit of claim.citations) {
      lines.push(`  - ${cit.verdict} (${cit.confidence}) ${cit.url} — ${cit.reason}`);
    }
  }
  return body + "\n" + lines.join("\n");
}

async function exportSelected() {
  const task = selectedTask.value;
  if (!task || !report.value?.answer) {
    showToast("还没有可导出的报告");
    return;
  }
  try {
    const name = `${slugify(task.query)}.md`;
    const savedPath = await saveTextFile(name, buildExportMarkdown());
    if (savedPath) showToast(`已导出：${savedPath}`);
  } catch (e) {
    showToast(`导出失败：${(e as Error).message}`);
  }
}

async function copySelected() {
  if (!report.value?.answer) return;
  try {
    await navigator.clipboard.writeText(report.value.answer);
    showToast("Markdown 已复制到剪贴板");
  } catch {
    showToast("复制失败（剪贴板不可用）");
  }
}

function reloadForm() {
  formKey.value += 1;
}

onMounted(async () => {
  await initDb();
  await refreshHistory();
  await connect();
});

onBeforeUnmount(() => {
  closeStream();
  if (pollTimer) window.clearInterval(pollTimer);
  if (toastTimer) window.clearTimeout(toastTimer);
});
</script>

<template>
  <div class="app">
    <header class="topbar">
      <div class="brand">
        <span class="brand-logo">⌘</span>
        <div>
          <div class="brand-name">GPTR Desktop</div>
          <div class="brand-sub">Deep Research Agent · 本地客户端</div>
        </div>
      </div>
      <div class="conn">
        <span class="conn-label muted small">后端地址</span>
        <input v-model="editBase" class="input base-input" placeholder="http://127.0.0.1:8000" @keydown.enter="connect" />
        <button class="btn" :disabled="connecting" @click="connect">{{ connecting ? "连接中…" : "连接" }}</button>
        <span class="conn-dot" :class="online ? 'dot-on' : 'dot-off'"></span>
        <span class="small" :class="online ? 'text-good' : 'text-bad'">{{ online ? "已连接" : "未连接" }}</span>
        <span class="runtime-tag" :title="isTauri ? 'Tauri 桌面端' : '浏览器预览'">{{ isTauri ? "Tauri" : "Web" }}</span>
      </div>
    </header>

    <div v-if="alertMsg" class="alert-bar">{{ alertMsg }}</div>

    <main class="layout">
      <aside class="left-col">
        <NewTaskForm :key="formKey" :busy="submitting" @submit="submitTask" />
        <button v-if="!isTauri" class="btn ghost small-btn" @click="reloadForm">重置表单</button>
        <TaskList
          :tasks="tasks"
          :selected-id="selectedTaskId"
          :history="history"
          :offline-history-id="offlineHistoryId"
          :online="online"
          @select="selectTask"
          @select-history="selectHistory"
          @delete-history="deleteLocalHistory"
        />
      </aside>

      <section class="right-col">
        <TaskDetail
          :task="selectedTask"
          :report="report"
          :events="events"
          :offline="!!offlineHistoryId"
          :stream-online="streamOnline"
          @cancel="cancelSelected"
          @retry="retrySelected"
          @export="exportSelected"
          @copy="copySelected"
        />
      </section>
    </main>

    <transition name="toast">
      <div v-if="toast" class="toast">{{ toast }}</div>
    </transition>
  </div>
</template>
