<template>
  <v-dialog
    :model-value="modelValue"
    max-width="540"
    scrollable
    :persistent="loading"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <v-card class="app-dialog mcp-dialog__card">
      <v-card-title class="text-h3 pa-4 pb-0 pl-6">
        {{ field(server ? 'editTitle' : 'title') }}
      </v-card-title>
      <v-card-text class="px-6 pt-5">
        <v-form
          id="mcp-server-form"
          ref="form"
          @submit.prevent="submit('save')"
        >
          <v-text-field
            v-model="name"
            :label="field('fields.name')"
            variant="outlined"
            :disabled="!!server"
            :hint="server ? undefined : field('tips.nameLockedAfterSave')"
            :persistent-hint="!server"
            :class="{ 'mb-2': !server }"
            :rules="[required('nameRequired')]"
          />
          <v-select
            v-model="transport"
            :label="field('fields.transport')"
            :items="transports"
            variant="outlined"
          />
          <template v-if="transport === 'stdio'">
            <v-text-field
              v-model="command"
              :label="field('fields.command')"
              placeholder="uvx"
              variant="outlined"
              :rules="[required('commandRequired')]"
            />
            <div v-if="args.length" class="text-body-2 mb-2">
              {{ field('fields.args') }}
            </div>
            <div
              v-for="(_, index) in args"
              :key="index"
              class="d-flex align-center ga-2 mb-2"
            >
              <v-text-field
                v-model="args[index]"
                :label="field('fields.argument', { index: index + 1 })"
                variant="outlined"
                density="compact"
                hide-details
              />
              <v-btn
                icon="mdi-close"
                variant="text"
                size="small"
                :ripple="false"
                :aria-label="field('buttons.removeArgument')"
                @click="args.splice(index, 1)"
              />
            </div>
            <v-btn
              variant="text"
              color="primary"
              prepend-icon="mdi-plus"
              class="mb-3"
              :ripple="false"
              @click="args.push('')"
            >
              {{ field('buttons.addArgument') }}
            </v-btn>
            <v-textarea
              v-model="env"
              :label="field('fields.env')"
              placeholder="KEY=value"
              variant="outlined"
              rows="2"
              auto-grow
              :disabled="clearStoredEnv"
              :rules="[keyValueRule]"
              :hint="field('tips.keyValue')"
              persistent-hint
            />
            <v-checkbox
              v-if="storedEnvConfigured"
              v-model="clearStoredEnv"
              :label="field('fields.clearStoredEnv')"
              color="primary"
              density="compact"
              hide-details
              class="mb-3"
            />
          </template>
          <template v-else>
            <v-text-field
              v-model="url"
              :label="field('fields.url')"
              placeholder="https://example.com/mcp"
              variant="outlined"
              :rules="[required('urlRequired'), urlRule]"
            />
            <v-select
              v-model="auth"
              :label="field('fields.authentication')"
              :items="authOptions"
              variant="outlined"
            />
            <v-text-field
              v-if="auth === 'bearer'"
              v-model="token"
              :label="field('fields.bearerToken')"
              type="password"
              autocomplete="off"
              variant="outlined"
              :rules="[required('tokenRequired')]"
            />
          </template>
          <button
            type="button"
            class="mcp-advanced-toggle"
            :aria-expanded="showAdvanced"
            aria-controls="mcp-advanced-settings"
            @click="showAdvanced = !showAdvanced"
          >
            <span>{{ field('fields.advanced') }}</span>
            <v-icon
              :icon="showAdvanced ? 'mdi-chevron-up' : 'mdi-chevron-down'"
              size="16"
              aria-hidden="true"
            />
          </button>
          <div v-show="showAdvanced" id="mcp-advanced-settings" class="pt-3">
            <template v-if="transport !== 'stdio'">
              <v-textarea
                v-model="headers"
                name="mcp-headers"
                :label="field('fields.headers')"
                placeholder="X-API-Key=value"
                variant="outlined"
                rows="2"
                auto-grow
                :disabled="clearStoredHeaders"
                :rules="[keyValueRule]"
                :hint="field('tips.keyValue')"
                persistent-hint
              />
              <v-checkbox
                v-if="storedHeadersConfigured"
                v-model="clearStoredHeaders"
                :label="field('fields.clearStoredHeaders')"
                color="primary"
                density="compact"
                hide-details
                class="mb-3"
              />
            </template>
            <v-text-field
              v-model="connectTimeout"
              name="mcp-connect-timeout"
              :label="field('fields.connectTimeout')"
              type="number"
              variant="outlined"
              :rules="[timeoutRule]"
            />
            <v-text-field
              v-model="readTimeout"
              name="mcp-read-timeout"
              :label="field('fields.readTimeout')"
              type="number"
              variant="outlined"
              :rules="[timeoutRule]"
            />
            <template v-if="!server">
              <v-btn
                v-if="!showImport"
                variant="text"
                size="small"
                class="px-0"
                :ripple="false"
                @click="showImport = true"
              >
                {{ field('buttons.importJson') }}
              </v-btn>
              <template v-else>
                <v-textarea
                  v-model="importText"
                  :label="field('fields.config')"
                  variant="outlined"
                  rows="3"
                  :error-messages="importError"
                />
                <v-btn variant="tonal" :ripple="false" @click="importConfig">
                  {{ field('buttons.importJson') }}
                </v-btn>
              </template>
            </template>
          </div>
        </v-form>
        <v-alert type="warning" variant="tonal" density="compact" class="mt-4">
          <span class="on-surface">{{ field('tips.connectionRisk') }}</span>
        </v-alert>
        <v-alert
          v-if="testMessage"
          :type="testMessage.type"
          variant="tonal"
          density="compact"
          class="mt-4"
          role="status"
        >
          {{ testMessage.text }}
        </v-alert>
      </v-card-text>
      <v-card-actions class="px-6 pb-4 flex-wrap ga-2">
        <v-btn
          variant="text"
          :ripple="false"
          :disabled="loading"
          @click="submit('test')"
        >
          {{ field('buttons.testConnection') }}
        </v-btn>
        <v-spacer />
        <v-btn
          variant="text"
          :ripple="false"
          :disabled="loading"
          @click="emit('update:modelValue', false)"
        >
          {{ field('buttons.cancel') }}
        </v-btn>
        <v-btn
          type="submit"
          form="mcp-server-form"
          color="primary"
          variant="tonal"
          :ripple="false"
          :loading="loading"
        >
          {{ field('buttons.save') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { useModuleI18n } from '@/i18n/composables';

interface ServerTestMessage {
  type: 'success' | 'warning' | 'error';
  text: string;
}

interface McpServerFormInput {
  name?: string;
  active?: boolean;
  transport?: string;
  command?: string;
  args?: unknown;
  env?: Record<string, unknown>;
  url?: string;
  headers?: Record<string, unknown>;
  headers_configured?: boolean;
  env_configured?: boolean;
  connect_timeout_seconds?: number | string | null;
  read_timeout_seconds?: number | string | null;
  [key: string]: unknown;
}

type ConfigField = Record<string, unknown>;

const props = defineProps<{
  modelValue: boolean;
  server?: McpServerFormInput | null;
  loading?: boolean;
  testMessage?: ServerTestMessage | null;
}>();

const emit = defineEmits<{
  (e: 'update:modelValue', value: boolean): void;
  (e: 'save', name: string, config: ConfigField): void;
  (e: 'test', name: string, config: ConfigField): void;
}>();

const { tm } = useModuleI18n('features/tooluse');
const field = (key: string, params?: Record<string, string | number>) =>
  tm(`dialogs.addServer.${key}`, params);
const transports = [
  { title: 'Streamable HTTP', value: 'streamable_http' },
  { title: 'stdio', value: 'stdio' },
];
const authOptions = computed(() => [
  { title: field('fields.authNone'), value: 'none' },
  { title: field('fields.bearerToken'), value: 'bearer' },
]);

const form = ref<{
  validate: () => Promise<{ valid: boolean; errors?: { id?: string }[] }>;
}>();
const name = ref('');
const transport = ref<'stdio' | 'streamable_http'>('streamable_http');
const command = ref('');
const args = ref<string[]>([]);
const env = ref('');
const url = ref('');
const auth = ref<'none' | 'bearer'>('none');
const token = ref('');
const headers = ref('');
const storedHeadersConfigured = ref(false);
const storedEnvConfigured = ref(false);
const clearStoredHeaders = ref(false);
const clearStoredEnv = ref(false);
const connectTimeout = ref('');
const readTimeout = ref('');
const showAdvanced = ref(false);
const showImport = ref(false);
const importText = ref('');
const importError = ref('');
let extraConfig: ConfigField = {};

const required = (key: string) => (value: unknown) =>
  (typeof value === 'string' && value.trim().length > 0) ||
  field(`fields.${key}`);
const keyValueRule = (value: string) =>
  value
    .split(/\r?\n/)
    .every(
      (line) =>
        !line.trim() ||
        (line.indexOf('=') > 0 &&
          Boolean(line.slice(0, line.indexOf('=')).trim())),
    ) || field('errors.keyValue');
const timeoutRule = (value: string) =>
  value === '' || Number(value) > 0 || field('errors.timeout');
const urlRule = (value: string) => {
  try {
    return (
      ['http:', 'https:'].includes(new URL(value).protocol) ||
      field('errors.url')
    );
  } catch {
    return field('errors.url');
  }
};
const keyValueText = (values: unknown) =>
  Object.entries((values || {}) as Record<string, unknown>)
    .map(([key, value]) => `${key}=${value}`)
    .join('\n');
const parseKeyValues = (text: string) =>
  Object.fromEntries(
    text
      .split(/\r?\n/)
      .filter((line) => line.trim())
      .map((line) => {
        const separator = line.indexOf('=');
        return [line.slice(0, separator).trim(), line.slice(separator + 1)];
      }),
  );

function loadConfig(config: McpServerFormInput) {
  const {
    transport: protocol,
    command: executable,
    args: argumentsList,
    env: environment,
    url: endpoint,
    headers: requestHeaders,
    headers_configured: headersConfigured,
    env_configured: envConfigured,
    connect_timeout_seconds: connectTimeoutSeconds,
    read_timeout_seconds: readTimeoutSeconds,
    name: _name,
    active: _active,
    tools: _tools,
    errlogs: _errlogs,
    connected: _connected,
    oldName: _oldName,
    connection_status: _connectionStatus,
    protocol_version: _protocolVersion,
    resource_count: _resourceCount,
    resource_template_count: _resourceTemplateCount,
    prompt_count: _promptCount,
    capabilities: _capabilities,
    tool_count: _toolCount,
    auth_status: _authStatus,
    ...extra
  } = config;
  extraConfig = extra;
  storedHeadersConfigured.value = headersConfigured === true;
  storedEnvConfigured.value = envConfigured === true;
  if (protocol === 'stdio') {
    transport.value = 'stdio';
  } else if (protocol === 'streamable_http') {
    transport.value = 'streamable_http';
  } else {
    transport.value = !endpoint && executable ? 'stdio' : 'streamable_http';
  }
  command.value = executable || '';
  args.value = Array.isArray(argumentsList)
    ? argumentsList.map((value) => String(value))
    : [];
  env.value = keyValueText(environment);
  url.value = endpoint || '';
  const headerEntries = Object.entries(requestHeaders || {});
  const bearerEntry = headerEntries.find(
    ([key, value]) =>
      key.toLowerCase() === 'authorization' &&
      /^Bearer\s+/i.test(String(value)),
  );
  auth.value = bearerEntry ? 'bearer' : 'none';
  token.value = bearerEntry
    ? String(bearerEntry[1]).replace(/^Bearer\s+/i, '')
    : '';
  headers.value = keyValueText(
    Object.fromEntries(
      headerEntries.filter(([key]) => key !== bearerEntry?.[0]),
    ),
  );
  connectTimeout.value =
    connectTimeoutSeconds === null || connectTimeoutSeconds === undefined
      ? ''
      : String(connectTimeoutSeconds);
  readTimeout.value =
    readTimeoutSeconds === null || readTimeoutSeconds === undefined
      ? ''
      : String(readTimeoutSeconds);
}

watch(
  () => props.modelValue,
  (open) => {
    if (!open) {
      token.value = '';
      importText.value = '';
      return;
    }
    name.value = props.server?.name || '';
    showAdvanced.value = false;
    showImport.value = false;
    importError.value = '';
    clearStoredHeaders.value = false;
    clearStoredEnv.value = false;
    loadConfig(props.server || {});
  },
);

function importConfig() {
  try {
    const config = JSON.parse(importText.value);
    if (config && typeof config === 'object' && 'mcpServers' in config) {
      throw new Error(field('errors.wrapper'));
    }
    if (
      !config ||
      typeof config !== 'object' ||
      Array.isArray(config) ||
      !(typeof config.command === 'string' || typeof config.url === 'string')
    ) {
      throw new Error(field('errors.configEmpty'));
    }
    loadConfig(config);
    showImport.value = false;
    importText.value = '';
    importError.value = '';
  } catch (error) {
    importError.value = field('errors.jsonFormat', {
      error: error instanceof Error ? error.message : String(error),
    });
  }
}

async function submit(action: 'save' | 'test') {
  if (props.loading) return;
  const validation = await form.value?.validate();
  if (validation?.valid === false) {
    if (
      (validation.errors ?? []).some(({ id }) =>
        ['mcp-headers', 'mcp-connect-timeout', 'mcp-read-timeout'].includes(
          id || '',
        ),
      )
    ) {
      showAdvanced.value = true;
    }
    return;
  }
  const config: ConfigField = { ...extraConfig };
  delete config.connect_timeout_seconds;
  delete config.read_timeout_seconds;
  if (connectTimeout.value !== '') {
    config.connect_timeout_seconds = Number(connectTimeout.value);
  }
  if (readTimeout.value !== '') {
    config.read_timeout_seconds = Number(readTimeout.value);
  }
  if (transport.value === 'stdio') {
    config.transport = 'stdio';
    config.command = command.value.trim();
    config.args = [...args.value];
    if (clearStoredEnv.value) {
      config.env = {};
    } else if (!storedEnvConfigured.value || env.value.trim() !== '') {
      config.env = parseKeyValues(env.value);
    }
  } else {
    config.transport = 'streamable_http';
    config.url = url.value.trim();
    let requestHeaders: Record<string, string> | undefined;
    if (clearStoredHeaders.value) {
      requestHeaders = {};
    } else if (
      auth.value === 'bearer' ||
      !storedHeadersConfigured.value ||
      headers.value.trim() !== ''
    ) {
      requestHeaders = parseKeyValues(headers.value);
    }
    if (auth.value === 'bearer' && requestHeaders) {
      for (const key of Object.keys(requestHeaders)) {
        if (key.toLowerCase() === 'authorization') {
          delete requestHeaders[key];
        }
      }
      requestHeaders.Authorization = `Bearer ${token.value.trim()}`;
    }
    if (requestHeaders) {
      config.headers = requestHeaders;
    }
  }
  const targetName = props.server?.name ?? name.value.trim();
  if (action === 'save') {
    emit('save', targetName, config);
  } else {
    emit('test', targetName, config);
  }
}
</script>

<style scoped>
.mcp-dialog__card {
  display: flex;
  flex-direction: column;
  max-height: min(88dvh, 960px);
}

.mcp-advanced-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 32px;
  padding: 0;
  border: 0;
  background: transparent;
  appearance: none;
  cursor: pointer;
  font-family: inherit;
  color: rgba(var(--v-theme-on-surface), var(--v-medium-emphasis-opacity));
  font-size: 0.875rem;
}

.mcp-advanced-toggle:hover,
.mcp-advanced-toggle:focus-visible {
  color: rgba(var(--v-theme-on-surface), var(--v-high-emphasis-opacity));
}
</style>
