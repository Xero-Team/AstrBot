import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { runInNewContext } from 'node:vm';

import { describe, expect, it } from 'vitest';

describe('T2I Shiki runtime', () => {
  it('parses grammars and themes only when highlighting a block', () => {
    const bundle = resolve(
      process.cwd(),
      '../astrbot/core/utils/t2i/template/shiki_runtime.iife.js',
    );
    const window = {};
    const loaded = [];
    // Observe parsing instead of relying on machine-dependent timing thresholds.
    runInNewContext(readFileSync(bundle, 'utf8'), {
      window,
      JSON: {
        stringify: JSON.stringify,
        parse(source) {
          const value = JSON.parse(source);
          if (value.scopeName || value.tokenColors) loaded.push(value.name);
          return value;
        },
      },
    });

    const { highlightAllCodeBlocks, normalizeLanguage, renderCodeToHtml } =
      window.AstrBotT2IShiki;
    expect(normalizeLanguage(' python:3-4 ')).toBe('python');
    highlightAllCodeBlocks({ querySelectorAll: () => [] }, 'github-dark');
    expect(loaded).toEqual([]);

    const python = renderCodeToHtml('print(42)', 'py', 'github-light');
    expect(python).toMatch(/shiki github-light.*>print<\/span>/);
    expect(renderCodeToHtml('print(42)', 'python', 'github-light')).toBe(
      python,
    );
    expect(loaded.sort()).toEqual(['github-light', 'python']);

    const md = renderCodeToHtml(
      '```js\nconst x = 1\n```',
      'markdown',
      'github-light',
    );
    expect(md).toMatch(/>const<\/span>/);

    const parentElement = { classList: { contains: () => false } };
    const code = {
      className: 'language-html',
      textContent: '<p>Hi</p>',
      parentElement,
    };
    highlightAllCodeBlocks({ querySelectorAll: () => [code] }, 'github-dark');
    expect(parentElement.outerHTML).toMatch(/shiki github-dark.*>p<\/span>/);
    expect(renderCodeToHtml('<x>', 'unknown')).toBe(
      renderCodeToHtml('<x>', 'text'),
    );
  });

  it('loads languages from fences nested in blockquotes and tight lists on a cold runtime', () => {
    const bundle = resolve(
      process.cwd(),
      '../astrbot/core/utils/t2i/template/shiki_runtime.iife.js',
    );
    const sources = [
      '> ```js\n> const x = 1\n> ```',
      '- ```js\n  const x = 1\n  ```',
    ];

    for (const source of sources) {
      const window = {};
      runInNewContext(readFileSync(bundle, 'utf8'), { window, JSON });

      const highlighted = window.AstrBotT2IShiki.renderCodeToHtml(
        source,
        'markdown',
        'github-light',
      );

      expect(highlighted).toMatch(/const<\/span>/);
    }
  });
});
