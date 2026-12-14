<script setup lang="ts">
import type { HistoryEntry, Task } from "../types";
import { STATUS_LABEL, formatTime } from "../utils";

defineProps<{
  tasks: Task[];
  selectedId: string | null;
  history: HistoryEntry[];
  offlineHistoryId: string | null;
  online: boolean;
}>();

const emit = defineEmits<{
  (e: "select", id: string): void;
  (e: "selectHistory", entry: HistoryEntry): void;
  (e: "deleteHistory", taskId: string): void;
}>();
</script>

<template>
  <div class="sidebar">
    <div class="section-head">
      <span>任务列表</span>
      <span class="muted small">{{ online ? tasks.length + " 个" : "离线" }}</span>
    </div>
    <div class="task-list">
      <div v-if="!tasks.length" class="empty-hint">
        {{ online ? "还没有任务，右侧创建一个吧" : "后端未连接" }}
      </div>
      <button
        v-for="task in tasks"
        :key="task.id"
        class="task-item"
        :class="{ active: task.id === selectedId && !offlineHistoryId }"
        @click="emit('select', task.id)"
      >
        <div class="task-item-top">
          <span class="task-query">{{ task.query }}</span>
          <span class="pill" :class="'pill-' + task.status">{{ STATUS_LABEL[task.status] || task.status }}</span>
        </div>
        <div class="progress-bar">
          <div class="progress-fill" :class="'fill-' + task.status" :style="{ width: Math.round((task.progress || 0) * 100) + '%' }"></div>
        </div>
        <div class="task-meta muted small">
          <span>{{ formatTime(task.created_at) }}</span>
          <span v-if="task.cost_usd > 0">${{ task.cost_usd.toFixed(4) }}</span>
          <span v-if="task.attempts > 1">第 {{ task.attempts }} 次尝试</span>
        </div>
      </button>
    </div>

    <div class="section-head history-head">
      <span>本地历史（离线可看）</span>
      <span class="muted small">{{ history.length }} 条</span>
    </div>
    <div class="task-list history-list">
      <div v-if="!history.length" class="empty-hint">完成的任务会自动缓存在本地 SQLite</div>
      <div
        v-for="entry in history"
        :key="entry.task_id"
        class="task-item history-item"
        :class="{ active: offlineHistoryId === entry.task_id }"
      >
        <button class="history-open" @click="emit('selectHistory', entry)">
          <div class="task-item-top">
            <span class="task-query">{{ entry.query }}</span>
            <span class="pill" :class="'pill-' + entry.status">{{ STATUS_LABEL[entry.status] || entry.status }}</span>
          </div>
          <div class="task-meta muted small">
            <span>缓存于 {{ formatTime(entry.saved_at) }}</span>
          </div>
        </button>
        <button class="icon-btn" title="删除本地缓存" @click.stop="emit('deleteHistory', entry.task_id)">✕</button>
      </div>
    </div>
  </div>
</template>
