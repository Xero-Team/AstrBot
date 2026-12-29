import DOMPurify, { type Config } from 'dompurify';

/**
 * Named DOMPurify allow-lists for the Dashboard.
 *
 * Every raw HTML binding in `dashboard/src` is rendered through
 * `SanitizedHtml.vue`, which sanitizes its HTML with one of these named
 * profiles. Keep profiles here instead of passing ad-hoc DOMPurify options at
 * call sites.
 */

const MARKDOWN_TAGS = [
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
  'div',
  'span',
];

const MARKDOWN_ATTRS = [
  'href',
  'src',
  'alt',
  'title',
  'target',
  'rel',
  'align',
];

const CONVERSATION_PREVIEW_TAGS = [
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
];

const CONVERSATION_PREVIEW_ATTRS = [
  'href',
  'src',
  'alt',
  'title',
  'align',
  'target',
  'rel',
  'referrerpolicy',
];

// README markdown is rendered with `html: true` and then augmented with
// generated heading ids, highlighted Shiki blocks, copy buttons, and SVG icons,
// so its profile also carries the code-block allow-list.
const README_TAGS = [
  ...MARKDOWN_TAGS,
  'details',
  'summary',
  'input',
  'button',
  'svg',
  'rect',
  'path',
  'polyline',
];

const README_ATTRS = [
  ...MARKDOWN_ATTRS,
  'class',
  'id',
  'type',
  'checked',
  'disabled',
  'open',
  'width',
  'height',
  'viewBox',
  'fill',
  'stroke',
  'stroke-width',
  'points',
  'd',
  'x',
  'y',
  'rx',
  'ry',
  'data-code-block-index',
  'style',
  'tabindex',
];

export type SanitizeProfile =
  | 'markdown'
  | 'markdownAnchors'
  | 'readme'
  | 'readmeCodeBlock'
  | 'conversationPreview'
  | 'configHint'
  | 'shiki';

export const SANITIZE_PROFILES: Record<SanitizeProfile, Config> = {
  /** Plugin README/changelog markdown before post-processing. */
  markdown: {
    ALLOWED_TAGS: MARKDOWN_TAGS,
    ALLOWED_ATTR: MARKDOWN_ATTRS,
  },
  /**
   * Plugin docs after post-processing adds heading ids for anchor links.
   * The initial render still uses `markdown`, so untrusted `id` attributes in
   * the source markdown are stripped before the generated ids are applied.
   */
  markdownAnchors: {
    ALLOWED_TAGS: MARKDOWN_TAGS,
    ALLOWED_ATTR: [...MARKDOWN_ATTRS, 'id'],
  },
  /** Final README dialog output: markdown plus highlighted code blocks. */
  readme: {
    ALLOWED_TAGS: README_TAGS,
    ALLOWED_ATTR: README_ATTRS,
  },
  /** Highlighted code block wrapper before it is injected into the README. */
  readmeCodeBlock: {
    ALLOWED_TAGS: [
      'div',
      'span',
      'button',
      'svg',
      'rect',
      'path',
      'polyline',
      'pre',
      'code',
    ],
    ALLOWED_ATTR: [
      'class',
      'title',
      'type',
      'width',
      'height',
      'viewBox',
      'fill',
      'stroke',
      'stroke-width',
      'points',
      'd',
      'x',
      'y',
      'rx',
      'ry',
      'style',
      'tabindex',
    ],
  },
  /** Conversation history markdown preview. */
  conversationPreview: {
    ALLOWED_TAGS: CONVERSATION_PREVIEW_TAGS,
    ALLOWED_ATTR: CONVERSATION_PREVIEW_ATTRS,
  },
  /** Config hint inline markdown, which may open links in a new tab. */
  configHint: {
    ADD_ATTR: ['target'],
  },
  /** Shiki-highlighted code output and its plain-text fallback. */
  shiki: {
    ALLOWED_TAGS: ['pre', 'code', 'span'],
    ALLOWED_ATTR: ['class', 'style'],
  },
};

export function sanitizeHtml(
  html: string | null | undefined,
  profile: SanitizeProfile,
): string {
  return DOMPurify.sanitize(html ?? '', SANITIZE_PROFILES[profile]);
}
