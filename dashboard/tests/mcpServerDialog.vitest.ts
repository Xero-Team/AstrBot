import { describe, expect, it, vi } from 'vitest';
import { flushPromises } from '@vue/test-utils';
import { ref } from 'vue';
import McpServerDialog from '@/components/extension/McpServerDialog.vue';
import ToolTable from '@/components/extension/componentPanel/components/ToolTable.vue';
import { useToolActions } from '@/components/extension/componentPanel/composables/useToolActions';
import type { ToolItem } from '@/domain/tools';
import { toolApi } from '@/api/v1';
import { mountWithVuetify } from './utils/mountWithVuetify';

vi.mock('@/api/v1', () => ({
  toolApi: {
    list: vi.fn(),
    setEnabled: vi.fn(),
    setParallel: vi.fn(),
    setParallelEnabled: vi.fn(),
    deleteSavedSettings: vi.fn(),
  },
}));

function inputByLabel(
  wrapper: ReturnType<typeof mountWithVuetify>,
  label: string,
) {
  const field = wrapper
    .findAllComponents({ name: 'VTextField' })
    .find((component) => component.props('label') === label);
  expect(field, `missing field ${label}`).toBeTruthy();
  return field!.find('input');
}

function buttonByText(text: string) {
  const button = Array.from(document.body.querySelectorAll('button')).find(
    (candidate) => candidate.textContent?.includes(text),
  );
  expect(button, `missing button ${text}`).toBeTruthy();
  return button as HTMLButtonElement;
}

describe('McpServerDialog', () => {
  it('saves a new Streamable HTTP server from the form', async () => {
    const wrapper = mountWithVuetify(McpServerDialog, {
      props: { modelValue: false, server: null },
    });
    await wrapper.setProps({ modelValue: true });
    await flushPromises();

    await inputByLabel(wrapper, 'Server Name').setValue('demo');
    await inputByLabel(wrapper, 'Server URL').setValue(
      'https://example.com/mcp',
    );
    await flushPromises();
    buttonByText('Save').click();
    await flushPromises();

    expect(wrapper.emitted('save')?.[0]).toEqual([
      'demo',
      {
        transport: 'streamable_http',
        url: 'https://example.com/mcp',
        headers: {},
      },
    ]);
    wrapper.unmount();
  });

  it('keeps the name locked and omits stored env when editing stdio', async () => {
    const wrapper = mountWithVuetify(McpServerDialog, {
      props: { modelValue: false, server: null },
    });
    await wrapper.setProps({
      modelValue: true,
      server: {
        name: 'demo',
        active: true,
        transport: 'stdio',
        command: 'python',
        args: ['-m', 'server'],
        env_configured: true,
        headers_configured: false,
      },
    });
    await flushPromises();

    expect(
      (inputByLabel(wrapper, 'Server Name').element as HTMLInputElement)
        .disabled,
    ).toBe(true);
    buttonByText('Save').click();
    await flushPromises();

    const [name, config] = wrapper.emitted('save')?.[0] as [
      string,
      Record<string, unknown>,
    ];
    expect(name).toBe('demo');
    expect(config).toMatchObject({
      transport: 'stdio',
      command: 'python',
      args: ['-m', 'server'],
    });
    expect(config).not.toHaveProperty('env');
    wrapper.unmount();
  });

  it('imports a single server object and rejects the mcpServers wrapper', async () => {
    const wrapper = mountWithVuetify(McpServerDialog, {
      props: { modelValue: false, server: null },
    });
    await wrapper.setProps({ modelValue: true });
    await flushPromises();

    buttonByText('Import JSON').click();
    await flushPromises();
    const textarea = wrapper
      .findAllComponents({ name: 'VTextarea' })
      .find((component) => component.props('label') === 'Server Configuration')
      ?.find('textarea');
    expect(textarea).toBeTruthy();
    await textarea!.setValue(
      JSON.stringify({
        mcpServers: { demo: { url: 'https://example.com/mcp' } },
      }),
    );
    buttonByText('Import JSON').click();
    await flushPromises();
    expect(document.body.textContent).toContain(
      'Import a single server configuration object',
    );

    await textarea!.setValue(
      JSON.stringify({
        transport: 'streamable_http',
        url: 'https://example.com/imported',
      }),
    );
    buttonByText('Import JSON').click();
    await flushPromises();
    expect(
      (inputByLabel(wrapper, 'Server URL').element as HTMLInputElement).value,
    ).toBe('https://example.com/imported');
    wrapper.unmount();
  });
});

describe('saved disabled tools', () => {
  it('deletes unregistered saved settings through toolApi', async () => {
    const toast = vi.fn();
    const saved = {
      name: 'saved-tool',
      description: '',
      active: false,
      registered: false,
      inactive_configured: true,
    } as ToolItem;
    const tools = ref<ToolItem[]>([saved]);
    const actions = useToolActions(tools, toast);
    vi.mocked(toolApi.deleteSavedSettings).mockResolvedValue({
      data: { status: 'ok', message: '' },
    } as never);

    await actions.deleteSavedToolSettings(saved, 'deleted', 'failed');

    expect(toolApi.deleteSavedSettings).toHaveBeenCalledWith('saved-tool');
    expect(toast).toHaveBeenCalledWith('deleted', 'success');
    expect(tools.value).toEqual([]);
  });

  it('renders unregistered tools and emits the delete action', async () => {
    const unregistered = {
      name: 'saved-tool',
      description: '',
      active: false,
      registered: false,
      inactive_configured: true,
    } as ToolItem;
    const wrapper = mountWithVuetify(ToolTable, {
      props: { items: [unregistered] },
    });
    await flushPromises();

    expect(wrapper.text()).toContain('Unregistered');
    const deleteButton = wrapper.find('button .mdi-delete-outline');
    expect(deleteButton.exists()).toBe(true);
    await deleteButton.element.closest('button')!.click();
    expect(wrapper.emitted('delete-saved-settings')?.[0]).toEqual([
      unregistered,
    ]);
    wrapper.unmount();
  });
});
