<script setup lang="ts">
import { computed } from "vue";
import { marked } from "marked";
import DOMPurify from "dompurify";

const props = defineProps<{ answer: string }>();

const html = computed(() => {
  const raw = marked.parse(props.answer || "", { async: false }) as string;
  const safe = DOMPurify.sanitize(raw, { ADD_ATTR: ["target"] });
  return safe.replace(/<a /g, '<a target="_blank" rel="noopener noreferrer" ');
});
</script>

<template>
  <div class="markdown-body" v-html="html"></div>
</template>
