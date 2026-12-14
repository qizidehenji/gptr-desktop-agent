<script setup lang="ts">
import { computed, ref } from "vue";
import type { StoredReport, Task, TaskEvent } from "../types";
import { STAGE_LABEL, STATUS_LABEL, formatDuration, formatTime } from "../utils";
import EventTimeline from "./EventTimeline.vue";
import FactCheckPanel from "./FactCheckPanel.vue";
import ReportView from "./ReportView.vue";

const props = defineProps<{
  task: Task | null;
  report: StoredReport | null;
  events: TaskEvent[];
  offline: boolean;
  streamOnline: boolean;
}>();

const emit = defineEmits<{
  (e: "cancel"): void;
  (e: "retry"): void;
  (e: "export"): void;
  (e: "copy"): void;
}>();

const tab = ref<"report" | "factcheck" | "events">("report");

const STAGES = ["research", "writing", "fact_checking", "finalizing", "completed"];

const stages = computed(() => {
  const enabled = props.task?.config?.fact_check !== false;
  return STAGES.filter((s) => s !== "fact_checking" || enabled);
});

const currentStageIndex = computed(() => {
  const t = props.task;
  if (!t) return -1;
  if (t.status === "succeeded") return stages.value.indexOf("completed");
  if (t.status === "cancelled" || t.status === "failed") return stages.value.length;
  return stages.value.indexOf(t.stage || "");
});

function stageState(index: number): "done" | "active" | "pending" {
  const current = currentStageIndex.value;
  if (index < current) return "done";
  if (index === current) return "active";
  return "pending";
}

const canCancel = computed(
  () => !!props.task && !props.offline && (props.task.status === "queued" || props.task.status === "running"),
);
const canRetry = computed(
  () =>
    !!props.task &&
    !props.offline &&
    (props.task.status === "failed" || props.task.status === "cancelled") &&
    props.task.attempts < props.task.max_attempts,
);

const statusLabel = computed(() => {
  const t = props.task;
  if (!t) return "";
  if (t.status === "running" && t.stage) return `${STATUS_LABEL[t.status]} · ${STAGE_LABEL[t.stage] || t.stage}`;
  return STATUS_LABEL[t.status] || t.status;
});
</script>

<template>
  <div v-if="!task" class="detail-empty">
    <div class="detail-empty-title">从左侧选择任务，或新建一个研究任务</div>
    <div class="muted">客户端会把完成的任务缓存到本地 SQLite，断网也能回看报告</div>
  </div>
  <div v-else class="detail">
    <div v-if="offline" class="offline-banner">正在查看本地历史快照（离线缓存）</div>

    <div class="detail-head">
      <div class="detail-query">{{ task.query }}</div>
      <div class="detail-tags">
        <span class="pill" :class="'pill-' + task.status">{{ statusLabel }}</span>
        <span class="tag">{{ task.report_type }}</span>
        <span class="tag">{{ task.tone }}</span>
        <span class="tag">尝试 {{ task.attempts }}/{{ task.max_attempts }}</span>
        <span class="tag">创建 {{ formatTime(task.created_at) }}</span>
        <span class="tag">耗时 {{ formatDuration(task.started_at, task.finished_at) }}</span>
        <span class="tag">成本 ${{ task.cost_usd.toFixed(4) }}</span>
        <span
          v-if="!offline && (task.status === 'running' || task.status === 'queued')"
          class="ws-state"
          :class="streamOnline ? 'ws-on' : 'ws-off'"
        >
          {{ streamOnline ? "实时连接" : "重连中…" }}
        </span>
      </div>
    </div>

    <div v-if="task.error" class="error-box">{{ task.error }}</div>

    <div class="stage-bar">
      <div v-for="(stage, i) in stages" :key="stage" class="stage-step" :class="'stage-' + stageState(i)">
        <span class="stage-dot">{{ stageState(i) === "done" ? "✓" : i + 1 }}</span>
        <span class="stage-name">{{ STAGE_LABEL[stage] || stage }}</span>
      </div>
    </div>
    <div class="progress-bar big">
      <div class="progress-fill" :class="'fill-' + task.status" :style="{ width: Math.round((task.progress || 0) * 100) + '%' }"></div>
    </div>

    <div class="actions">
      <button v-if="canCancel" class="btn danger" @click="emit('cancel')">取消任务</button>
      <button v-if="canRetry" class="btn" @click="emit('retry')">重试</button>
      <button v-if="report && !offline" class="btn" @click="emit('copy')">复制 Markdown</button>
      <button v-if="report" class="btn" @click="emit('export')">导出 .md</button>
      <span class="muted small" v-if="task.step_costs && Object.keys(task.step_costs).length">
        分项成本：<template v-for="(cost, step) in task.step_costs" :key="step">{{ step }} ${{ Number(cost).toFixed(4) }}　</template>
      </span>
    </div>

    <div class="tabs">
      <button class="tab" :class="{ active: tab === 'report' }" @click="tab = 'report'">
        报告<span v-if="report" class="tab-badge">{{ (report.answer || "").length }}</span>
      </button>
      <button class="tab" :class="{ active: tab === 'factcheck' }" @click="tab = 'factcheck'">
        引用校验
        <span v-if="task.fact_check" class="tab-badge">{{ task.fact_check.summary.checked_claims }}</span>
      </button>
      <button class="tab" :class="{ active: tab === 'events' }" @click="tab = 'events'">
        事件日志<span v-if="events.length" class="tab-badge">{{ events.length }}</span>
      </button>
    </div>

    <div class="tab-body">
      <template v-if="tab === 'report'">
        <ReportView v-if="report && report.answer" :answer="report.answer" />
        <div v-else class="empty-hint pad">
          {{ task.status === "succeeded" ? "报告尚未加载" : "报告生成后会显示在这里" }}
        </div>
      </template>
      <template v-else-if="tab === 'factcheck'">
        <FactCheckPanel :fact-check="task.fact_check" />
      </template>
      <template v-else>
        <EventTimeline :events="events" />
      </template>
    </div>
  </div>
</template>
