<script setup lang="ts">
import { computed } from 'vue';
import { sanitizeHtml, type SanitizeProfile } from '@/utils/sanitize';

const props = withDefaults(
  defineProps<{
    html: string | null | undefined;
    profile: SanitizeProfile;
    tag?: 'div' | 'span';
  }>(),
  {
    tag: 'div',
  },
);

const cleanHtml = computed(() => sanitizeHtml(props.html, props.profile));
</script>

<template>
  <div v-if="tag === 'div'" v-html="cleanHtml"></div>
  <span v-else v-html="cleanHtml"></span>
</template>
