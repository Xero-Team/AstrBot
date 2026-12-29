import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import { mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import SanitizedHtml from '@/components/shared/SanitizedHtml.vue';
import { sanitizeHtml } from '@/utils/sanitize';

const WRAPPER_PATH = 'src/components/shared/SanitizedHtml.vue';

function sourceFiles(directory: string): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const entryPath = join(directory, entry.name);
    if (entry.isDirectory()) return sourceFiles(entryPath);
    return [entryPath];
  });
}

function filesContaining(pattern: RegExp): string[] {
  return sourceFiles('src')
    .filter((path) => pattern.test(readFileSync(path, 'utf8')))
    .map((path) => relative('.', path).replaceAll('\\', '/'))
    .sort();
}

describe('SanitizedHtml', () => {
  it('sanitizes markdown HTML and keeps safe link attributes', () => {
    const wrapper = mount(SanitizedHtml, {
      props: {
        html: [
          '<p onclick="alert(1)">safe</p>',
          '<script>alert(1)</script>',
          '<a href="javascript:alert(1)">bad</a>',
          '<a href="https://example.com" target="_blank" rel="noopener noreferrer">good</a>',
        ].join(''),
        profile: 'markdown',
      },
    });

    expect(wrapper.element.tagName).toBe('DIV');
    expect(wrapper.find('script').exists()).toBe(false);
    expect(wrapper.find('p').attributes('onclick')).toBeUndefined();
    expect(wrapper.find('a[href^="javascript:"]').exists()).toBe(false);
    const link = wrapper.find('a[href="https://example.com"]');
    expect(link.attributes('target')).toBe('_blank');
    expect(link.attributes('rel')).toBe('noopener noreferrer');
  });

  it('renders the inline span variant and forwards class and listeners', async () => {
    const onClick = vi.fn();
    const wrapper = mount(SanitizedHtml, {
      props: {
        html: '<strong>hint</strong>',
        profile: 'configHint',
        tag: 'span',
      },
      attrs: {
        class: 'important-hint',
        onClick,
      },
    });

    expect(wrapper.element.tagName).toBe('SPAN');
    expect(wrapper.classes()).toContain('important-hint');
    expect(wrapper.find('strong').text()).toBe('hint');
    await wrapper.trigger('click');
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('keeps shiki markup while dropping executable attributes', () => {
    const html = sanitizeHtml(
      '<pre class="shiki" style="color:#000" onclick="alert(1)"><code><span class="line" style="color:#111">const</span></code></pre><img src=x onerror=alert(1)>',
      'shiki',
    );

    expect(html).toContain('<pre class="shiki" style="color:#000">');
    expect(html).toContain(
      '<span class="line" style="color:#111">const</span>',
    );
    expect(html).not.toContain('onclick');
    expect(html).not.toContain('<img');
  });

  it('keeps config hint target attributes and strips scripts', () => {
    const html = sanitizeHtml(
      '<a href="https://example.com" target="_blank">docs</a><script>x()</script>',
      'configHint',
    );

    expect(html).toBe('<a href="https://example.com" target="_blank">docs</a>');
  });

  it('keeps readme code block markup and conversation preview attributes', () => {
    const code = sanitizeHtml(
      '<div class="code-block-wrapper"><button class="copy-code-btn" title="Copy"><svg viewBox="0 0 24 24"><path d="M0 0"></path></svg></button><pre class="shiki"><code><span style="color:#000">x</span></code></pre></div>',
      'readmeCodeBlock',
    );
    expect(code).toContain('class="code-block-wrapper"');
    expect(code).toContain('class="copy-code-btn"');
    expect(code).toContain('<path d="M0 0"></path>');

    const preview = sanitizeHtml(
      '<a href="https://example.com" target="_blank" rel="noopener noreferrer">ok</a><img src="https://example.com/a.png" referrerpolicy="no-referrer"><div>not allowed</div>',
      'conversationPreview',
    );
    expect(preview).toContain('rel="noopener noreferrer"');
    expect(preview).toContain('referrerpolicy="no-referrer"');
    expect(preview).not.toContain('<div>');
  });
});

describe('v-html sanitization boundary', () => {
  it('keeps v-html inside SanitizedHtml.vue only without inline lint waivers', () => {
    expect(filesContaining(/v-html/)).toEqual([WRAPPER_PATH]);
    expect(filesContaining(/vue\/no-v-html/)).toEqual([]);
  });
});
