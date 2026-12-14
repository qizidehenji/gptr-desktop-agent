<script setup lang="ts">
import { reactive } from "vue";
import type { NewTaskPayload } from "../types";
import { REPORT_TYPE_OPTIONS, TONE_OPTIONS } from "../utils";

const props = defineProps<{ busy: boolean }>();
const emit = defineEmits<{ (e: "submit", payload: NewTaskPayload): void }>();

const form = reactive({
  query: "",
  report_type: "research_report",
  report_source: "web",
  tone: "Objective",
  budget: "" as string,
  max_attempts: 1,
  fact_check: true,
});

function submit() {
  const query = form.query.trim();
  if (!query || props.busy) return;
  let budget: number | null = null;
  if (form.budget.trim() !== "") {
    const parsed = Number(form.budget);
    if (Number.isFinite(parsed) && parsed > 0) budget = parsed;
  }
  emit("submit", {
    query,
    report_type: form.report_type,
    report_source: form.report_source,
    tone: form.tone,
    budget_usd: budget,
    max_attempts: Number(form.max_attempts) || 1,
    fact_check: form.fact_check,
  });
}
</script>

<template>
  <form class="card form" @submit.prevent="submit">
    <div class="form-title">新建研究任务</div>
    <textarea
      v-model="form.query"
      class="input query-input"
      rows="3"
      placeholder="输入要研究的主题或问题，例如：2026 年国产大模型 Agent 框架对比"
      @keydown.ctrl.enter="submit"
    ></textarea>

    <div class="form-row">
      <label>报告类型</label>
      <select v-model="form.report_type" class="input">
        <option v-for="opt in REPORT_TYPE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
      </select>
    </div>
    <div class="form-grid">
      <div class="form-row">
        <label>来源</label>
        <select v-model="form.report_source" class="input">
          <option value="web">Web 检索</option>
          <option value="local">本地文档</option>
          <option value="hybrid">混合</option>
        </select>
      </div>
      <div class="form-row">
        <label>语气</label>
        <select v-model="form.tone" class="input">
          <option v-for="opt in TONE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
        </select>
      </div>
    </div>
    <div class="form-grid">
      <div class="form-row">
        <label>预算上限 USD（可选）</label>
        <input v-model="form.budget" class="input" type="number" min="0.0001" step="0.01" placeholder="不限" />
      </div>
      <div class="form-row">
        <label>最大尝试次数</label>
        <input v-model.number="form.max_attempts" class="input" type="number" min="1" max="5" />
      </div>
    </div>
    <label class="checkbox-row">
      <input v-model="form.fact_check" type="checkbox" />
      <span>完成后做引用校验（LLM-as-judge）</span>
    </label>

    <button class="btn primary submit-btn" type="submit" :disabled="busy || !form.query.trim()">
      {{ busy ? "提交中…" : "开始研究" }}
    </button>
  </form>
</template>
