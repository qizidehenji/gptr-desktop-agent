<script setup lang="ts">
import { computed } from "vue";
import type { TaskEvent } from "../types";
import { STAGE_LABEL, STATUS_LABEL, formatTime } from "../utils";

const props = defineProps<{ events: TaskEvent[] }>();

function describe(event: TaskEvent): string {
  const p = event.payload || {};
  switch (event.type) {
    case "status":
      return `${STATUS_LABEL[p.status] || p.status}${p.error ? " · " + p.error : ""}${p.retry ? " · 重试" : ""}`;
    case "stage":
      return `${STAGE_LABEL[p.stage] || p.stage}（${Math.round((p.progress || 0) * 100)}%）`;
    case "cost":
      return `累计 $${Number(p.cost_usd || 0).toFixed(4)} · 分项 ${Object.entries(p.step_costs || {})
        .map(([k, v]) => `${k}=$${Number(v).toFixed(4)}`)
        .join(", ")}`;
    case "fact_check":
      return `支撑率 ${Math.round(((p.summary?.support_rate ?? 0) as number) * 100)}% · 校验 ${p.summary?.checked_claims ?? 0} 条`;
    case "sources":
      return `收集到 ${(p.urls || []).length} 个来源`;
    case "log":
      return `[${p.kind || "log"}] ${p.output ?? p.content ?? ""}`;
    default:
      return JSON.stringify(p).slice(0, 160);
  }
}

const rows = computed(() => props.events);
</script>

<template>
  <div class="timeline">
    <div v-if="!rows.length" class="empty-hint pad">暂无事件</div>
    <div v-for="event in rows" :key="event.seq" class="timeline-row" :class="'evt-' + event.type">
      <span class="timeline-seq muted small">#{{ event.seq }}</span>
      <span class="timeline-time muted small">{{ formatTime(event.created_at) }}</span>
      <span class="timeline-type">{{ event.type }}</span>
      <span class="timeline-desc">{{ describe(event) }}</span>
    </div>
  </div>
</template>
