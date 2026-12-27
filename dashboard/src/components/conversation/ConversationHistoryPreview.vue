<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import MarkdownIt from 'markdown-it';
import DOMPurify from 'dompurify';
import { useModuleI18n } from '@/i18n/composables';

const PREVIEW_PAGE_SIZE = 30;

const props = defineProps<{ messages: unknown[] }>();
const { tm } = useModuleI18n('features/conversation');
const markdownEnabled = ref(true);
const fontSize = ref(13);
const visibleLimit = ref(PREVIEW_PAGE_SIZE);
const settingsKey = 'conversation.preview.reading';

try {
  const saved = JSON.parse(localStorage.getItem(settingsKey) || 'null');
  if (typeof saved?.markdown === 'boolean')
    markdownEnabled.value = saved.markdown;
  if (
    Number.isInteger(saved?.fontSize) &&
    saved.fontSize >= 12 &&
    saved.fontSize <= 18
  ) {
    fontSize.value = saved.fontSize;
  }
} catch {
  /* storage unavailable */
}

watch([markdownEnabled, fontSize], () => {
  try {
    localStorage.setItem(
      settingsKey,
      JSON.stringify({
        markdown: markdownEnabled.value,
        fontSize: fontSize.value,
      }),
    );
  } catch {
    /* storage unavailable */
  }
});

const markdown = new MarkdownIt({ html: false, breaks: true, linkify: true });
const defaultLinkOpen =
  markdown.renderer.rules.link_open ||
  ((tokens, idx, options, _env, self) =>
    self.renderToken(tokens, idx, options));
markdown.renderer.rules.link_open = (tokens, idx, options, env, self) => {
  const token = tokens[idx];
  token.attrSet('target', '_blank');
  token.attrSet('rel', 'noopener noreferrer');
  return defaultLinkOpen(tokens, idx, options, env, self);
};
const defaultImage =
  markdown.renderer.rules.image ||
  ((tokens, idx, options, _env, self) =>
    self.renderToken(tokens, idx, options));
markdown.renderer.rules.image = (tokens, idx, options, env, self) => {
  tokens[idx].attrSet('referrerpolicy', 'no-referrer');
  return defaultImage(tokens, idx, options, env, self);
};
const knownRoles = [
  'user',
  'assistant',
  'system',
  'developer',
  'tool',
  'function',
];

type PreviewPart = {
  kind: 'text' | 'image' | 'data';
  text: string;
  html?: string;
  label?: string;
};

function asRecord(value: unknown): Record<string, unknown> | null {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  return null;
}

function textFromContentItem(item: unknown): string | null {
  if (typeof item === 'string') return item;
  const record = asRecord(item);
  if (record?.type === 'text' && typeof record.text === 'string') {
    return record.text;
  }
  return null;
}

function imageUrlFromContentItem(item: unknown): string | null {
  const record = asRecord(item);
  if (record?.type !== 'image_url') return null;
  const imageUrl = asRecord(record.image_url);
  if (typeof imageUrl?.url !== 'string') return null;
  if (
    !/^(https?:\/\/|data:image\/(png|jpeg|jpg|gif|webp);base64,)/i.test(
      imageUrl.url,
    )
  ) {
    return null;
  }
  return imageUrl.url;
}

const markdownSanitizeOptions = {
  ALLOWED_TAGS: [
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'p',
    'br',
    'hr',
    'ul',
    'ol',
    'li',
    'blockquote',
    'pre',
    'code',
    'a',
    'img',
    'table',
    'thead',
    'tbody',
    'tr',
    'th',
    'td',
    'strong',
    'em',
    'del',
    's',
  ],
  ALLOWED_ATTR: [
    'href',
    'src',
    'alt',
    'title',
    'align',
    'target',
    'rel',
    'referrerpolicy',
  ],
};

function renderTextHtml(text: string): string {
  return DOMPurify.sanitize(markdown.render(text), markdownSanitizeOptions);
}

function roleLabel(role: string): string {
  if (knownRoles.includes(role)) {
    return tm(`workspace.preview.roles.${role}`);
  }
  if (role === 'unknown') {
    return tm('status.unknown');
  }
  return role;
}

function contentItemPart(item: unknown): PreviewPart | null {
  const text = textFromContentItem(item);
  if (text !== null) {
    if (!text.length) return null;
    return {
      kind: 'text',
      text,
      html: markdownEnabled.value ? renderTextHtml(text) : undefined,
    };
  }
  const imageUrl = imageUrlFromContentItem(item);
  if (imageUrl) {
    return { kind: 'image', text: imageUrl };
  }
  return { kind: 'data', text: JSON.stringify(item, null, 2) };
}

function toolCallData(call: unknown): unknown {
  const record = asRecord(call);
  const fn = asRecord(record?.function);
  if (fn && typeof fn.arguments === 'string') {
    try {
      return {
        ...record,
        function: { ...fn, arguments: JSON.parse(fn.arguments) },
      };
    } catch {
      return call;
    }
  }
  return call;
}

function toolCallPart(call: unknown): PreviewPart {
  const fn = asRecord(asRecord(call)?.function);
  const nameSuffix = typeof fn?.name === 'string' ? ` · ${fn.name}` : '';
  return {
    kind: 'data',
    label: `${tm('workspace.preview.toolCall')}${nameSuffix}`,
    text: JSON.stringify(toolCallData(call), null, 2),
  };
}

function contentParts(message: Record<string, unknown>): PreviewPart[] {
  const parts: PreviewPart[] = [];
  const content = Array.isArray(message.content)
    ? message.content
    : [message.content];

  for (const item of content) {
    if (item === null || item === undefined) continue;
    const part = contentItemPart(item);
    if (part) parts.push(part);
  }

  if (
    typeof message.reasoning_content === 'string' &&
    message.reasoning_content
  ) {
    parts.push({
      kind: 'data',
      label: tm('workspace.preview.reasoning'),
      text: message.reasoning_content,
    });
  }

  if (Array.isArray(message.tool_calls)) {
    for (const call of message.tool_calls) {
      parts.push(toolCallPart(call));
    }
  }

  return parts;
}

function buildPreviewRecord(entry: unknown) {
  const message = asRecord(entry) ?? { content: entry };
  const role = typeof message.role === 'string' ? message.role : 'unknown';
  const parts = contentParts(message);
  if (!parts.length && !Object.hasOwn(message, 'content')) {
    parts.push({ kind: 'data', text: JSON.stringify(entry, null, 2) });
  }
  return {
    role,
    label: roleLabel(role),
    name: typeof message.name === 'string' ? message.name : '',
    toolCallId:
      typeof message.tool_call_id === 'string' ? message.tool_call_id : '',
    parts,
  };
}

const previewMessages = computed(() =>
  props.messages.filter((entry) => {
    const record = asRecord(entry);
    return record?.role !== '_checkpoint';
  }),
);
const windowStart = computed(() =>
  Math.max(0, previewMessages.value.length - visibleLimit.value),
);
const visibleMessages = computed(() =>
  previewMessages.value.slice(windowStart.value),
);
const earlierCount = computed(() =>
  Math.min(windowStart.value, PREVIEW_PAGE_SIZE),
);

watch([() => props.messages, () => props.messages.length], () => {
  visibleLimit.value = PREVIEW_PAGE_SIZE;
});

const records = computed(() =>
  visibleMessages.value.map((entry) => buildPreviewRecord(entry)),
);
</script>

<template>
  <div class="history-preview" :data-font-size="String(fontSize)">
    <div class="reading-toolbar">
      <span class="record-count">{{
        tm('workspace.preview.messageCount', { count: previewMessages.length })
      }}</span>
      <div class="reading-controls">
        <button
          type="button"
          class="markdown-toggle"
          :class="{ 'markdown-toggle--active': markdownEnabled }"
          :aria-pressed="markdownEnabled"
          :aria-label="tm('workspace.preview.markdown')"
          :title="tm('workspace.preview.markdown')"
          @click="markdownEnabled = !markdownEnabled"
        >
          <span class="toggle-indicator" aria-hidden="true" />
          Markdown
        </button>
        <div
          class="font-controls"
          role="group"
          :aria-label="tm('workspace.preview.fontSize')"
        >
          <button
            type="button"
            :disabled="fontSize <= 12"
            :aria-label="tm('workspace.preview.smallerText')"
            :title="tm('workspace.preview.smallerText')"
            @click="fontSize--"
          >
            <v-icon size="13" aria-hidden="true">mdi-minus</v-icon>
          </button>
          <output
            :aria-label="tm('workspace.preview.fontSize')"
            aria-live="polite"
            >{{ fontSize }}px</output
          >
          <button
            type="button"
            :disabled="fontSize >= 18"
            :aria-label="tm('workspace.preview.largerText')"
            :title="tm('workspace.preview.largerText')"
            @click="fontSize++"
          >
            <v-icon size="13" aria-hidden="true">mdi-plus</v-icon>
          </button>
        </div>
      </div>
    </div>

    <div
      class="history-records"
      tabindex="0"
      role="region"
      :aria-label="tm('workspace.preview.title')"
    >
      <div v-if="!records.length" class="history-empty">
        {{ tm('workspace.preview.empty') }}
      </div>
      <button
        v-if="windowStart > 0"
        type="button"
        class="show-earlier"
        @click="visibleLimit += PREVIEW_PAGE_SIZE"
      >
        {{ tm('workspace.preview.showEarlier', { count: earlierCount }) }}
      </button>
      <article
        v-for="(record, index) in records"
        :key="windowStart + index"
        class="history-record"
        :class="{ 'history-record--user': record.role === 'user' }"
      >
        <header class="record-header">
          <span class="record-index">{{
            String(windowStart + index + 1).padStart(2, '0')
          }}</span>
          <span
            class="record-role"
            :class="{ 'record-role--assistant': record.role === 'assistant' }"
            >{{ record.label }}</span
          >
          <span v-if="record.name" class="record-name">{{ record.name }}</span>
          <span
            v-if="record.toolCallId"
            class="record-call-id"
            :title="record.toolCallId"
            >{{ record.toolCallId }}</span
          >
        </header>
        <div class="record-body">
          <span v-if="!record.parts.length" class="empty-content">{{
            tm('status.emptyContent')
          }}</span>
          <template v-for="(part, partIndex) in record.parts" :key="partIndex">
            <!-- eslint-disable vue/no-v-html -- part.html is sanitized by DOMPurify. -->
            <div
              v-if="part.kind === 'text' && markdownEnabled"
              class="record-markdown"
              v-html="part.html"
            />
            <!-- eslint-enable vue/no-v-html -->
            <pre v-else-if="part.kind === 'text'" class="record-text">{{
              part.text
            }}</pre>
            <img
              v-else-if="part.kind === 'image'"
              class="record-image"
              :src="part.text"
              :alt="tm('workspace.preview.image')"
              loading="lazy"
              referrerpolicy="no-referrer"
            />
            <details v-else class="record-data">
              <summary>
                <v-icon size="13" aria-hidden="true">mdi-chevron-right</v-icon
                >{{ part.label || tm('workspace.preview.structuredData') }}
              </summary>
              <pre>{{ part.text }}</pre>
            </details>
          </template>
        </div>
      </article>
    </div>
  </div>
</template>

<style scoped>
.history-preview {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
  min-width: 0;
  color: rgb(var(--v-theme-on-surface));
  --preview-font-size: 13px;
}
.history-preview[data-font-size='12'] {
  --preview-font-size: 12px;
}
.history-preview[data-font-size='13'] {
  --preview-font-size: 13px;
}
.history-preview[data-font-size='14'] {
  --preview-font-size: 14px;
}
.history-preview[data-font-size='15'] {
  --preview-font-size: 15px;
}
.history-preview[data-font-size='16'] {
  --preview-font-size: 16px;
}
.history-preview[data-font-size='17'] {
  --preview-font-size: 17px;
}
.history-preview[data-font-size='18'] {
  --preview-font-size: 18px;
}

.reading-toolbar,
.reading-controls,
.font-controls,
.markdown-toggle,
.record-header {
  display: flex;
  align-items: center;
}

.reading-toolbar {
  flex: 0 0 auto;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 16px;
  border-block: 1px solid rgba(var(--v-theme-on-surface), 0.07);
  font-size: var(--astrbot-meta-size);
}

.record-count,
.record-index,
.record-call-id,
.empty-content,
.history-empty {
  color: rgba(var(--v-theme-on-surface), 0.5);
}

.reading-controls {
  gap: 10px;
}

.reading-controls button {
  background: transparent;
  border: 0;
  color: inherit;
  cursor: pointer;
}

.markdown-toggle {
  gap: 6px;
  min-height: 30px;
  padding: 0 7px;
  border-radius: 6px;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.markdown-toggle--active {
  color: rgb(var(--v-theme-primary));
}

.toggle-indicator {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
  opacity: 0.4;
}

.markdown-toggle--active .toggle-indicator {
  opacity: 1;
}

.font-controls {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 6px;
  overflow: hidden;
}

.font-controls button {
  display: grid;
  place-items: center;
  min-width: var(--astrbot-control-size);
  height: var(--astrbot-control-size);
}

.font-controls button:disabled {
  opacity: 0.3;
  cursor: default;
}
.font-controls output {
  min-width: 38px;
  text-align: center;
  font-variant-numeric: tabular-nums;
}
.reading-controls button:hover:not(:disabled) {
  background: rgba(var(--v-theme-on-surface), 0.05);
}
.reading-controls button:focus-visible,
.record-data summary:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: -2px;
}

.history-records {
  flex: 1;
  min-height: 0;
  overflow: auto;
  overscroll-behavior: contain;
  scrollbar-gutter: stable;
}

.history-empty {
  padding: 48px 16px;
  text-align: center;
  font-size: 13px;
}
.show-earlier {
  display: block;
  width: 100%;
  padding: 12px 18px;
  border-bottom: 1px solid rgba(var(--v-theme-on-surface), 0.07);
  color: rgb(var(--v-theme-primary));
  font-size: 12px;
  text-align: center;
  cursor: pointer;
}
.show-earlier:hover {
  background: rgba(var(--v-theme-on-surface), 0.05);
}
.show-earlier:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: -2px;
}
.history-record {
  padding: 16px 18px;
}
.history-record--user {
  background: rgba(var(--v-theme-on-surface), 0.055);
}
.history-record + .history-record {
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.07);
}
.record-header {
  gap: 8px;
  margin-bottom: 9px;
  font-size: var(--astrbot-meta-size);
  min-width: 0;
}
.record-index {
  font-variant-numeric: tabular-nums;
  font-size: var(--astrbot-meta-size);
}
.record-role {
  font-weight: 650;
  flex-shrink: 0;
}
.record-role--assistant {
  color: rgb(var(--v-theme-primary));
}
.record-name,
.record-call-id {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.record-call-id {
  margin-left: auto;
  font-family: monospace;
  font-size: var(--astrbot-meta-size);
}
.record-body {
  font-size: var(--preview-font-size);
  line-height: 1.65;
  overflow-wrap: anywhere;
}
.record-body > * + * {
  margin-top: 10px;
}
.record-text {
  white-space: pre-wrap;
  font: inherit;
  margin: 0;
}
.record-image,
.record-markdown :deep(img) {
  display: inline-block;
  max-width: min(100%, 144px);
  max-height: 104px;
  margin: 4px 6px 4px 0;
  object-fit: contain;
  vertical-align: top;
  border-radius: 6px;
}

.record-data {
  border: 1px solid rgba(var(--v-theme-on-surface), 0.09);
  border-radius: 7px;
  overflow: hidden;
}

.record-data summary {
  display: flex;
  align-items: center;
  gap: 5px;
  padding: 7px 9px;
  background: rgba(var(--v-theme-on-surface), 0.025);
  cursor: pointer;
  font-size: 0.92em;
  list-style: none;
}

.record-data summary::-webkit-details-marker {
  display: none;
}
.record-data summary :deep(.v-icon) {
  flex-shrink: 0;
  transition: transform 0.15s;
}
.record-data[open] summary :deep(.v-icon) {
  transform: rotate(90deg);
}
.record-data pre {
  margin: 0;
  padding: 10px;
  overflow: auto;
  max-height: 360px;
  white-space: pre-wrap;
}
.record-data pre,
.record-markdown :deep(pre),
.record-markdown :deep(code) {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 0.92em;
}
.record-markdown {
  overflow: hidden;
}
.record-markdown :deep(p) {
  margin: 0 0 0.7em;
}
.record-markdown :deep(> :last-child) {
  margin-bottom: 0;
}
.record-markdown :deep(h1),
.record-markdown :deep(h2),
.record-markdown :deep(h3),
.record-markdown :deep(h4),
.record-markdown :deep(h5),
.record-markdown :deep(h6) {
  font-size: 1.08em;
  font-weight: 650;
  line-height: 1.5;
  margin: 1em 0 0.5em;
}
.record-markdown :deep(> :first-child) {
  margin-top: 0;
}
.record-markdown :deep(ul),
.record-markdown :deep(ol) {
  padding-left: 1.6em;
  margin-bottom: 0.7em;
}
.record-markdown :deep(li + li) {
  margin-top: 0.2em;
}
.record-markdown :deep(pre) {
  overflow-x: auto;
  padding: 10px 12px;
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.045);
  margin-bottom: 0.7em;
}
.record-markdown :deep(code) {
  padding: 0.1em 0.3em;
  border-radius: 3px;
  background: rgba(var(--v-theme-on-surface), 0.055);
}
.record-markdown :deep(pre code) {
  padding: 0;
  background: none;
  font-size: inherit;
}
.record-markdown :deep(blockquote) {
  margin: 0 0 0.7em;
  padding: 2px 12px;
  border-left: 3px solid rgba(var(--v-theme-on-surface), 0.18);
  color: rgba(var(--v-theme-on-surface), 0.68);
}
.record-markdown :deep(table) {
  display: block;
  overflow-x: auto;
  border-collapse: collapse;
  margin-bottom: 0.7em;
}
.record-markdown :deep(th),
.record-markdown :deep(td) {
  padding: 5px 9px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
}
.record-markdown :deep(th) {
  background: rgba(var(--v-theme-on-surface), 0.04);
  font-weight: 600;
}
.record-markdown :deep(a) {
  color: rgb(var(--v-theme-primary));
  text-decoration: underline;
}
.record-markdown :deep(hr) {
  border: 0;
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  margin: 1em 0;
}

@media (max-width: 600px) {
  .history-record {
    padding: 14px;
  }
  .reading-toolbar {
    padding-inline: 12px;
  }
}
</style>
