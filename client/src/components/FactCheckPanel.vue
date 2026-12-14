<script setup lang="ts">
import type { FactCheckResult } from "../types";
import { VERDICT_LABEL } from "../utils";

defineProps<{ factCheck: FactCheckResult | null }>();
</script>

<template>
  <div v-if="!factCheck" class="empty-hint pad">
    该任务没有引用校验结果（创建任务时未开启，或任务尚未完成）。
  </div>
  <div v-else class="factcheck">
    <div class="fc-summary">
      <div class="fc-stat">
        <div class="fc-stat-value">{{ factCheck.summary.checked_claims }}</div>
        <div class="fc-stat-label">校验引用句</div>
      </div>
      <div class="fc-stat">
        <div class="fc-stat-value">{{ Math.round(factCheck.summary.support_rate * 100) }}%</div>
        <div class="fc-stat-label">支撑率</div>
      </div>
      <div class="fc-stat good">
        <div class="fc-stat-value">{{ factCheck.summary.supported }}</div>
        <div class="fc-stat-label">有支撑</div>
      </div>
      <div class="fc-stat warn">
        <div class="fc-stat-value">{{ factCheck.summary.partial }}</div>
        <div class="fc-stat-label">部分支撑</div>
      </div>
      <div class="fc-stat bad">
        <div class="fc-stat-value">{{ factCheck.summary.unsupported }}</div>
        <div class="fc-stat-label">无支撑</div>
      </div>
      <div class="fc-stat muted-stat">
        <div class="fc-stat-value">{{ factCheck.summary.unverifiable }}</div>
        <div class="fc-stat-label">无法核验</div>
      </div>
    </div>
    <div class="fc-meta muted small">
      模型 {{ factCheck.summary.model }} · 平均置信度 {{ factCheck.summary.avg_confidence }} · 校验成本
      ${{ factCheck.summary.cost_usd.toFixed(4) }} · 耗时 {{ factCheck.summary.elapsed_ms }} ms
      <span v-if="factCheck.summary.skipped_claims > 0">
        · 因超过上限跳过 {{ factCheck.summary.skipped_claims }} 条
      </span>
    </div>

    <div v-if="!factCheck.claims.length" class="empty-hint pad">
      报告中没有检测到带来源链接的引用句（小模型可能没有输出内联引用，换用 DeepSeek 等模型效果更好）。
    </div>
    <div v-else class="fc-claims">
      <div v-for="claim in factCheck.claims" :key="claim.id" class="fc-claim">
        <div class="fc-claim-head">
          <span class="verdict-badge" :class="'verdict-' + claim.verdict">{{ VERDICT_LABEL[claim.verdict] || claim.verdict }}</span>
          <span class="fc-claim-id">#{{ claim.id }}</span>
          <span class="fc-claim-text">{{ claim.claim }}</span>
        </div>
        <details v-for="(cit, idx) in claim.citations" :key="idx" class="fc-citation" :open="claim.verdict !== 'supported'">
          <summary>
            <span class="verdict-dot" :class="'verdict-' + cit.verdict"></span>
            <span class="verdict-text">{{ VERDICT_LABEL[cit.verdict] || cit.verdict }}</span>
            <span class="muted small">置信度 {{ cit.confidence }}</span>
            <span class="fc-url">{{ cit.url }}</span>
          </summary>
          <div class="fc-citation-body">
            <div v-if="cit.reason"><span class="muted">理由：</span>{{ cit.reason }}</div>
            <div v-if="cit.evidence"><span class="muted">证据：</span>“{{ cit.evidence }}”</div>
            <div v-if="!cit.reason && !cit.evidence" class="muted">（无附加说明）</div>
          </div>
        </details>
      </div>
    </div>
  </div>
</template>
