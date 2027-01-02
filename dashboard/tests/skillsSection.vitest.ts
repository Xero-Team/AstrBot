import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { flushPromises } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import SkillsSection from '@/components/extension/SkillsSection.vue';
import SkillEditorDialog from '@/components/extension/SkillEditorDialog.vue';
import SkillUploadDialog from '@/components/extension/SkillUploadDialog.vue';
import { useToastStore } from '@/stores/toast';
import { mountWithVuetify } from './utils/mountWithVuetify';

const skillsSection = readFileSync(
  resolve(process.cwd(), 'src/components/extension/SkillsSection.vue'),
  'utf8',
);

const api = vi.hoisted(() => ({
  list: vi.fn(),
  delete: vi.fn(),
  uploadBatch: vi.fn(),
  getConfig: vi.fn(),
  listFiles: vi.fn(),
  getFile: vi.fn(),
  updateFile: vi.fn(),
}));

vi.mock('@/api/v1', () => ({
  skillApi: {
    list: api.list,
    delete: api.delete,
    uploadBatch: api.uploadBatch,
    listFiles: api.listFiles,
    getFile: api.getFile,
    updateFile: api.updateFile,
  },
  systemConfigApi: {
    get: api.getConfig,
  },
}));

vi.mock('@guolao/vue-monaco-editor', () => ({
  VueMonacoEditor: { template: '<div class="monaco-stub"></div>' },
}));

vi.mock('@/utils/monacoLoader', () => ({}));

const localSkills = [
  {
    name: 'local-one',
    description: 'First local skill',
    path: '/skills/local-one',
    active: true,
    source_type: 'local_only',
  },
  {
    name: 'local-two',
    description: 'Second local skill',
    path: '/skills/local-two',
    active: true,
    source_type: 'local_only',
  },
];

const readOnlySkills = [
  {
    name: 'builtin-skill',
    description: 'Builtin preset',
    path: '/skills/builtin',
    active: true,
    source_type: 'builtin_preset',
    readonly: true,
  },
  {
    name: 'plugin-skill',
    description: 'From a plugin',
    path: '/skills/plugin',
    active: true,
    source_type: 'plugin',
    plugin_name: 'demo-plugin',
    plugin_active: true,
  },
];

function ok(data: unknown) {
  return { data: { status: 'ok', data } };
}

function findButton(
  wrapper: { findAll: (selector: string) => Array<{ text: () => string }> },
  label: string,
) {
  const button = wrapper
    .findAll('button')
    .find((item) => item.text().replace(/\s+/g, ' ').trim() === label);
  expect(button).toBeTruthy();
  return button!;
}

describe('SkillsSection builtin presets', () => {
  it('renders builtin sources and keeps their operations readonly', () => {
    expect(skillsSection).toContain("sourceType === 'builtin_preset'");
    expect(skillsSection).toContain('isBuiltinPresetSkill(skill)');
    expect(skillsSection).toContain('skill.readonly === true');
    expect(skillsSection).toContain('isReadOnlySourceSkill(skill)');
    expect(skillsSection).toContain("tm('skills.builtinReadonly')");
  });

  it('keeps skills from disabled plugins visible but non-interactive', () => {
    expect(skillsSection).toContain('plugin_active?: boolean');
    expect(skillsSection).toContain('isInactivePluginSkill(skill)');
    expect(skillsSection).toContain('skill-list-item--inactive');
    expect(skillsSection).toContain("tm('skills.pluginDisabled')");
  });

  it('opens the skill editor fullscreen on compact viewports', () => {
    expect(skillsSection).toContain(':fullscreen="$vuetify.display.mdAndDown"');
    expect(skillsSection).toContain('max-height: none;');
    expect(skillsSection).toContain('overflow-y: auto;');
    expect(skillsSection).toContain('min-height: 40vh;');
  });

  it('adds local skill batch deletion with confirmation and partial feedback', () => {
    expect(skillsSection).toContain('startBatchSelection');
    expect(skillsSection).toContain('deleteSelectedSkills');
    expect(skillsSection).toContain('skillApi.delete(name)');
    expect(skillsSection).toContain("tm('skills.batchDeletePartial'");
    expect(skillsSection).toContain('mdi-select-multiple');
    expect(skillsSection).toContain(':clickable="!batchSelectionEnabled"');
  });
});

describe('SkillsSection editor dialog behavior', () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((res) => {
      resolve = res;
    });
    return { promise, resolve };
  }

  function findDialogButton(label: string) {
    const button = Array.from(document.body.querySelectorAll('button')).find(
      (item) => item.textContent?.replace(/\s+/g, ' ').trim() === label,
    );
    expect(button).toBeTruthy();
    return button!;
  }

  async function mountAndOpenEditor() {
    const wrapper = mountWithVuetify(SkillsSection, {
      global: {
        stubs: { VueMonacoEditor: { template: '<div />' } },
      },
    });
    await flushPromises();
    const item = wrapper
      .findAll('.outlined-action-list-item')
      .find((element) => element.text().includes('local-one'));
    expect(item).toBeTruthy();
    await item!.trigger('click');
    await flushPromises();
    return wrapper;
  }

  beforeEach(() => {
    vi.clearAllMocks();
    api.list.mockImplementation(async () => ok([...localSkills]));
    api.listFiles.mockResolvedValue(
      ok({
        path: '',
        entries: [
          {
            name: 'SKILL.md',
            path: 'SKILL.md',
            type: 'file',
            editable: true,
          },
        ],
      }),
    );
    api.getFile.mockResolvedValue(
      ok({ path: 'SKILL.md', content: 'original', editable: true }),
    );
    api.updateFile.mockResolvedValue(ok({}));
    api.getConfig.mockResolvedValue(
      ok({ config: { provider_settings: { computer_use_runtime: 'local' } } }),
    );
  });

  it('confirms dialog dismissal and keeps unsaved content when discarded', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
    const wrapper = await mountAndOpenEditor();
    const dialog = wrapper.findComponent(SkillEditorDialog);
    expect(dialog.props('show')).toBe(true);
    expect(dialog.props('filePath')).toBe('SKILL.md');

    dialog.vm.$emit('update:content', 'edited');
    dialog.vm.$emit('dirty');
    await flushPromises();
    expect(dialog.props('fileDirty')).toBe(true);

    dialog.vm.$emit('update:show', false);
    await flushPromises();
    expect(confirm).toHaveBeenCalledWith(
      'This file has unsaved changes. Discard them?',
    );
    expect(dialog.props('show')).toBe(true);
    expect(dialog.props('content')).toBe('edited');
    expect(dialog.props('fileDirty')).toBe(true);

    confirm.mockReturnValue(true);
    dialog.vm.$emit('update:show', false);
    await flushPromises();
    expect(dialog.props('show')).toBe(false);
    expect(dialog.props('content')).toBe('');
    expect(dialog.props('fileDirty')).toBe(false);
    wrapper.unmount();
  });

  it('keeps newer edits when a pending save resolves and ignores dismissal while saving', async () => {
    const save = deferred<unknown>();
    api.updateFile.mockReturnValue(save.promise);
    const wrapper = await mountAndOpenEditor();
    const dialog = wrapper.findComponent(SkillEditorDialog);

    dialog.vm.$emit('update:content', 'first edit');
    dialog.vm.$emit('dirty');
    await flushPromises();

    const saveButton = findDialogButton('Save file');
    expect(saveButton.disabled).toBe(false);
    saveButton.click();
    await flushPromises();
    expect(api.updateFile).toHaveBeenCalledWith(
      'local-one',
      'SKILL.md',
      'first edit',
    );
    expect(dialog.props('saving')).toBe(true);

    dialog.vm.$emit('update:show', false);
    await flushPromises();
    expect(dialog.props('show')).toBe(true);

    dialog.vm.$emit('update:content', 'second edit');
    dialog.vm.$emit('dirty');
    await flushPromises();

    save.resolve(ok({}));
    await flushPromises();
    expect(dialog.props('saving')).toBe(false);
    expect(dialog.props('fileDirty')).toBe(true);
    expect(dialog.props('content')).toBe('second edit');
    expect(useToastStore().current?.message ?? '').not.toContain(
      'Saved successfully',
    );
    wrapper.unmount();
  });

  it('shows an inline error and toast when the active file save fails', async () => {
    api.updateFile.mockResolvedValue({
      data: { status: 'error', message: 'disk full' },
    });
    const wrapper = await mountAndOpenEditor();
    const dialog = wrapper.findComponent(SkillEditorDialog);

    dialog.vm.$emit('update:content', 'edited');
    dialog.vm.$emit('dirty');
    await flushPromises();
    findDialogButton('Save file').click();
    await flushPromises();

    expect(dialog.props('saving')).toBe(false);
    expect(dialog.props('fileDirty')).toBe(true);
    expect(dialog.props('error')).toBe('disk full');
    expect(document.body.textContent).toContain('disk full');
    expect(useToastStore().current?.message).toBe('disk full');
    wrapper.unmount();
  });

  it('prefixes a stale save failure with its file path when another file is open', async () => {
    api.listFiles.mockResolvedValue(
      ok({
        path: '',
        entries: [
          {
            name: 'SKILL.md',
            path: 'SKILL.md',
            type: 'file',
            editable: true,
          },
          {
            name: 'NOTES.md',
            path: 'NOTES.md',
            type: 'file',
            editable: true,
          },
        ],
      }),
    );
    api.getFile.mockImplementation(async (_name: string, path: string) =>
      ok({
        path,
        content: path === 'NOTES.md' ? 'notes' : 'original',
        editable: true,
      }),
    );
    const save = deferred<unknown>();
    api.updateFile.mockReturnValue(save.promise);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    const wrapper = await mountAndOpenEditor();
    const dialog = wrapper.findComponent(SkillEditorDialog);

    dialog.vm.$emit('update:content', 'edited');
    dialog.vm.$emit('dirty');
    await flushPromises();
    findDialogButton('Save file').click();
    await flushPromises();

    const notesButton = Array.from(
      document.body.querySelectorAll('button, [role="button"]'),
    ).find(
      (item) => item.textContent?.replace(/\s+/g, ' ').trim() === 'NOTES.md',
    );
    expect(notesButton).toBeTruthy();
    notesButton!.click();
    await flushPromises();
    expect(dialog.props('filePath')).toBe('NOTES.md');

    save.resolve({ data: { status: 'error', message: 'disk full' } });
    await flushPromises();
    expect(dialog.props('filePath')).toBe('NOTES.md');
    expect(dialog.props('error')).toBe('');
    expect(useToastStore().current?.message).toBe('SKILL.md: disk full');
    wrapper.unmount();
  });

  it('opens skill file entries with Enter and Space from the keyboard', async () => {
    const entries = [
      { name: 'SKILL.md', path: 'SKILL.md', type: 'file', editable: true },
      { name: 'notes', path: 'notes', type: 'directory', editable: false },
    ];
    const wrapper = mountWithVuetify(SkillEditorDialog, {
      props: {
        show: true,
        fullscreen: false,
        skillName: 'local-one',
        currentDir: '',
        entries,
        filePath: '',
        content: '',
        fileEditable: false,
        fileDirty: false,
        loadingFiles: false,
        loadingFile: false,
        saving: false,
        error: '',
      },
      global: {
        stubs: { VueMonacoEditor: { template: '<div />' } },
      },
    });
    await flushPromises();

    const file = document.body.querySelector(
      '[role="button"][aria-label="SKILL.md"]',
    );
    expect(file).toBeTruthy();
    file!.dispatchEvent(
      new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
    );
    expect(wrapper.emitted('openEntry')?.[0]?.[0]).toMatchObject({
      path: 'SKILL.md',
    });
    file!.dispatchEvent(
      new KeyboardEvent('keydown', { key: ' ', bubbles: true }),
    );
    expect(wrapper.emitted('openEntry')?.[1]?.[0]).toMatchObject({
      path: 'SKILL.md',
    });
    wrapper.unmount();
  });
});

describe('SkillsSection batch delete behavior', () => {
  let currentSkills: Array<Record<string, unknown>>;

  beforeEach(() => {
    vi.clearAllMocks();
    currentSkills = [...localSkills, ...readOnlySkills];
    api.list.mockImplementation(async () => ok(currentSkills));
    api.getConfig.mockResolvedValue(
      ok({ config: { provider_settings: { computer_use_runtime: 'local' } } }),
    );
    api.delete.mockImplementation(async (name: string) => {
      if (name === 'local-two') {
        return { data: { status: 'error', message: 'still in use' } };
      }
      currentSkills = currentSkills.filter((skill) => skill.name !== name);
      return ok({});
    });
  });

  it('selects only deletable skills and keeps failed names after a partial batch delete', async () => {
    const wrapper = mountWithVuetify(SkillsSection, {
      global: {
        stubs: { VueMonacoEditor: { template: '<div />' } },
      },
    });
    await flushPromises();

    await findButton(wrapper, 'Select').trigger('click');
    await flushPromises();

    expect(
      wrapper.find('[aria-label="Select Skill builtin-skill"]').exists(),
    ).toBe(false);
    expect(
      wrapper.find('[aria-label="Select Skill plugin-skill"]').exists(),
    ).toBe(false);

    const localOne = wrapper.get('[aria-label="Select Skill local-one"]');
    const localTwo = wrapper.get('[aria-label="Select Skill local-two"]');
    await localOne.trigger('click');
    await localTwo.trigger('click');
    await flushPromises();

    await findButton(wrapper, 'Delete selected (2)').trigger('click');
    await flushPromises();

    const dialogTargets = Array.from(
      document.body.querySelectorAll('.batch-delete-target'),
    ).map((item) => item.textContent?.replace(/\s+/g, ' ').trim());
    expect(dialogTargets).toEqual(['local-one', 'local-two']);

    const confirmDelete = Array.from(
      document.body.querySelectorAll('button'),
    ).find(
      (item) => item.textContent?.replace(/\s+/g, ' ').trim() === 'Delete 2',
    );
    expect(confirmDelete).toBeTruthy();
    confirmDelete?.click();
    await flushPromises();

    expect(api.delete.mock.calls.map((call) => call[0])).toEqual([
      'local-one',
      'local-two',
    ]);
    expect(useToastStore().current?.message).toContain(
      'Deleted 1; failed to delete 1',
    );
    const leftover = wrapper.get('[aria-label="Select Skill local-two"]');
    const leftoverInput = leftover.element.matches('input')
      ? leftover.element
      : leftover.get('input').element;
    expect((leftoverInput as HTMLInputElement).checked).toBe(true);
    expect(wrapper.find('[aria-label="Select Skill local-one"]').exists()).toBe(
      false,
    );

    wrapper.unmount();
  });
});

describe('SkillsSection upload batch chunking', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.list.mockImplementation(async () => ok([...localSkills]));
    api.getConfig.mockResolvedValue(
      ok({ config: { provider_settings: { computer_use_runtime: 'local' } } }),
    );
  });

  it('splits selections over the server batch cap into sequential requests', async () => {
    api.uploadBatch.mockImplementation(async (files: File[]) => ({
      data: {
        status: 'ok',
        message: `All ${files.length} skill(s) uploaded successfully.`,
        data: {
          total: files.length,
          succeeded: files.map((file) => ({
            filename: file.name,
            name: file.name.replace(/\.zip$/i, ''),
          })),
          failed: [],
          skipped: [],
        },
      },
    }));
    const wrapper = mountWithVuetify(SkillsSection, {
      global: {
        stubs: { VueMonacoEditor: { template: '<div />' } },
      },
    });
    await flushPromises();

    const dialog = wrapper.findComponent(SkillUploadDialog);
    const files = Array.from(
      { length: 10 },
      (_, index) =>
        new File(['zip'], `skill-${index}.zip`, {
          type: 'application/zip',
        }),
    );
    dialog.vm.$emit('addFiles', files);
    await flushPromises();
    dialog.vm.$emit('confirm');
    await flushPromises();

    expect(api.uploadBatch).toHaveBeenCalledTimes(2);
    expect(api.uploadBatch.mock.calls[0][0]).toHaveLength(8);
    expect(api.uploadBatch.mock.calls[1][0]).toHaveLength(2);
    expect(api.uploadBatch.mock.calls[0][0][0].name).toBe('skill-0.zip');
    expect(api.uploadBatch.mock.calls[1][0][0].name).toBe('skill-8.zip');
    wrapper.unmount();
  });

  it('summarizes every chunk instead of only the last chunk result', async () => {
    api.uploadBatch
      .mockImplementationOnce(async (files: File[]) => ({
        data: {
          status: 'ok',
          message: 'Partial success: 0/8 skill(s) uploaded.',
          data: {
            total: files.length,
            succeeded: [],
            failed: files.map((file) => ({
              filename: file.name,
              error: 'invalid archive',
            })),
            skipped: [],
          },
        },
      }))
      .mockImplementationOnce(async (files: File[]) => ({
        data: {
          status: 'ok',
          message: `All ${files.length} skill(s) uploaded successfully.`,
          data: {
            total: files.length,
            succeeded: files.map((file) => ({
              filename: file.name,
              name: file.name.replace(/\.zip$/i, ''),
            })),
            failed: [],
            skipped: [],
          },
        },
      }));
    const wrapper = mountWithVuetify(SkillsSection, {
      global: {
        stubs: { VueMonacoEditor: { template: '<div />' } },
      },
    });
    await flushPromises();

    const dialog = wrapper.findComponent(SkillUploadDialog);
    const files = Array.from(
      { length: 10 },
      (_, index) =>
        new File(['zip'], `skill-${index}.zip`, {
          type: 'application/zip',
        }),
    );
    dialog.vm.$emit('addFiles', files);
    await flushPromises();
    dialog.vm.$emit('confirm');
    await flushPromises();

    expect(api.uploadBatch).toHaveBeenCalledTimes(2);
    expect(useToastStore().current?.message).toContain(
      '2 of 10 file(s) uploaded, 8 failed, 0 skipped',
    );
    wrapper.unmount();
  });
});
