<template>
  <div class="local-permission-matrix">
    <v-progress-linear
      v-if="runtimeLoading && !runtime"
      indeterminate
      color="primary"
    />
    <v-alert
      v-else-if="!runtime"
      type="warning"
      variant="tonal"
      density="compact"
    >
      {{ tm('runtimeUnknown') }}
    </v-alert>

    <v-table class="permission-table">
      <thead>
        <tr>
          <th scope="col">{{ tm('role') }}</th>
          <th scope="col" class="text-center">{{ tm('execution') }}</th>
          <th scope="col" class="shell-column text-center">
            {{ tm('shellCommands') }}
          </th>
          <th scope="col" class="text-center">{{ tm('network') }}</th>
          <th scope="col" class="text-center">{{ tm('filesystem') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="role in roles" :key="role" :aria-label="tm(`roles.${role}`)">
          <th scope="row">{{ tm(`roles.${role}`) }}</th>
          <td :data-label="tm('execution')">
            <div class="execution-cell">
              <v-checkbox-btn
                :model-value="policy(role, false).allow_execution"
                :disabled="permissionLocks[role].execution"
                :aria-label="`${tm(`roles.${role}`)} · ${tm('execution')}`"
                :color="
                  executionBlockedRoles.includes(role) ? 'warning' : 'primary'
                "
                density="compact"
                @update:model-value="
                  updatePermission(role, { allow_execution: Boolean($event) })
                "
              />
              <v-tooltip
                v-if="
                  permissionLocks[role].execution &&
                  isolationUnavailable &&
                  policy(role, false).filesystem_scope === 'workspace'
                "
                location="top"
                open-on-click
                :max-width="360"
                :text="executionUnavailableHint"
              >
                <template #activator="{ props: helpProps }">
                  <button
                    v-bind="helpProps"
                    type="button"
                    class="permission-note"
                    :aria-label="`${tm(`roles.${role}`)} · ${tm('execution')} · ${tm('requiresIsolation')}`"
                  >
                    <v-icon size="14" aria-hidden="true"
                      >mdi-lock-outline</v-icon
                    >
                    <span>{{ tm('requiresIsolation') }}</span>
                  </button>
                </template>
              </v-tooltip>
              <span
                v-else-if="executionBlockedRoles.includes(role)"
                class="execution-status text-warning text-caption"
              >
                {{ tm('executionInactive') }}
                <v-tooltip
                  location="top"
                  open-on-click
                  :max-width="480"
                  :text="
                    tm('executionBlocked', {
                      role: tm(`roles.${role}`),
                      reason: isolationFailureReason,
                    })
                  "
                >
                  <template #activator="{ props: helpProps }">
                    <button
                      v-bind="helpProps"
                      type="button"
                      class="scope-help"
                      :aria-label="tm('executionInactiveHelp')"
                    >
                      <v-icon size="14" aria-hidden="true"
                        >mdi-help-circle-outline</v-icon
                      >
                    </button>
                  </template>
                </v-tooltip>
              </span>
            </div>
          </td>
          <td :data-label="tm('shellCommands')">
            <div class="shell-controls">
              <v-select
                class="shell-select"
                :model-value="
                  shellFilters[role].invalidMode
                    ? null
                    : shellFilters[role].mode
                "
                :items="shellModes"
                :placeholder="
                  shellFilters[role].invalidMode
                    ? tm('shellModeInvalid')
                    : undefined
                "
                :aria-label="`${tm(`roles.${role}`)} · ${tm('shellCommands')}`"
                variant="outlined"
                density="compact"
                hide-details
                @update:model-value="updateShellMode(role, $event)"
              />
              <ListConfigItem
                v-if="
                  !shellFilters[role].invalidMode &&
                  shellFilters[role].mode !== 'none'
                "
                :key="shellFilters[role].mode"
                button-only
                :disabled="!shellFilters[role].entries"
                :button-text="tm('shellEdit')"
                :model-value="shellFilters[role].entries"
                :dialog-title="shellFilters[role].title"
                :dialog-hint="tm(`shellHints.${shellFilters[role].mode}`)"
                @update:model-value="updateShellList(role, $event)"
              />
            </div>
          </td>
          <td :data-label="tm('network')">
            <div class="network-cell">
              <v-select
                :model-value="policy(role).network.mode"
                :items="networkModeItems"
                :disabled="permissionLocks[role].network"
                :aria-label="
                  networkAlwaysOn(role)
                    ? `${tm(`roles.${role}`)} · ${tm('network')} · ${tm('networkAlwaysOn')}`
                    : `${tm(`roles.${role}`)} · ${tm('network')}`
                "
                variant="outlined"
                density="compact"
                hide-details
                @update:model-value="
                  updatePermission(role, {
                    network: { ...policy(role, false).network, mode: $event },
                  })
                "
              />
              <span
                v-if="networkAlwaysOn(role)"
                class="text-caption text-medium-emphasis"
                >{{ networkAlwaysOnHint }}</span
              >
              <v-btn
                variant="text"
                size="small"
                :disabled="!canEditNetworkRules(role)"
                @click="openNetworkDialog(role)"
              >
                {{ tm('networkRules') }}
              </v-btn>
            </div>
          </td>
          <td :data-label="tm('filesystem')">
            <div class="filesystem-cell">
              <v-select
                :model-value="policy(role, false).filesystem_scope"
                :items="scopeItems"
                :disabled="!runtime"
                :aria-label="`${tm(`roles.${role}`)} · ${tm('filesystem')}`"
                variant="outlined"
                density="compact"
                hide-details
                @update:model-value="
                  updatePermission(role, { filesystem_scope: $event })
                "
              />
              <v-btn
                variant="text"
                size="small"
                :disabled="!runtime"
                @click="openFilesystemDialog(role)"
              >
                {{ tm('denyRules') }}
              </v-btn>
              <v-btn
                variant="text"
                size="small"
                :disabled="!runtime"
                @click="openSocketDialog(role)"
              >
                {{ tm('socketRules') }}
              </v-btn>
            </div>
          </td>
        </tr>
      </tbody>
    </v-table>

    <template v-for="role in roles" :key="role">
      <v-alert
        v-if="shellFilters[role].invalid"
        type="warning"
        variant="tonal"
        density="compact"
        class="isolation-alert"
      >
        {{ tm('shellFallback', { role: tm(`roles.${role}`) }) }}
      </v-alert>
      <v-alert
        v-for="list in shellFilters[role].invalidInactiveLists"
        :key="list.key"
        type="warning"
        variant="tonal"
        density="compact"
        class="isolation-alert"
      >
        <div class="d-flex align-center flex-wrap ga-2">
          {{
            tm('invalidInactiveList', {
              role: tm(`roles.${role}`),
              mode: tm(`shellModes.${list.mode}`),
            })
          }}
          <ListConfigItem
            button-only
            :button-text="tm('shellEdit')"
            :model-value="list.entries"
            :dialog-title="
              tm('shellTitle', {
                role: tm(`roles.${role}`),
                mode: tm(`shellModes.${list.mode}`),
              })
            "
            :dialog-hint="tm(`shellHints.${list.mode}`)"
            @update:model-value="
              updateShellInactiveList(role, list.key, $event)
            "
          />
        </div>
      </v-alert>
    </template>

    <v-alert
      v-if="isolationUnavailable"
      type="warning"
      variant="tonal"
      density="compact"
      class="isolation-alert"
    >
      <div>{{ isolationUnavailableAlert }}</div>
      <details v-if="runtime?.sandbox?.error" class="sandbox-diagnostics mt-2">
        <summary>{{ tm('runtime.errorDetails') }}</summary>
        <pre class="mt-2">{{ runtime.sandbox.error }}</pre>
      </details>
    </v-alert>
    <v-alert
      v-if="memberHasElevatedAccess"
      type="warning"
      variant="tonal"
      density="compact"
      class="isolation-alert"
    >
      {{ tm('memberWarning') }}
    </v-alert>
    <v-alert
      type="info"
      variant="tonal"
      density="compact"
      class="isolation-alert"
    >
      <div>{{ tm('mcpPluginScopeNotice') }}</div>
      <div class="mt-2 text-body-2">{{ tm('mcpPluginScopeNoticeAction') }}</div>
    </v-alert>
    <v-alert
      v-if="hasNativePolicy"
      type="warning"
      variant="tonal"
      density="compact"
    >
      {{ tm('nativeWarning') }}
    </v-alert>
    <v-alert
      v-if="hasDenyGlob && isLinux"
      type="info"
      variant="tonal"
      density="compact"
    >
      {{ tm('globWarning') }}
    </v-alert>
    <v-alert type="info" variant="tonal" density="compact">
      {{ tm('hardLinkWarning') }}
    </v-alert>

    <v-dialog v-model="networkDialog" max-width="560">
      <v-card>
        <v-card-title>{{ tm('networkDialog.title') }}</v-card-title>
        <v-card-text>
          <v-checkbox
            v-model="draft.allow_private_network"
            :label="tm('networkDialog.private')"
            density="compact"
          />
          <v-checkbox
            v-model="draft.allow_loopback"
            :label="tm('networkDialog.loopback')"
            density="compact"
          />
          <v-textarea
            v-model="draft.allowed_domains"
            :label="tm('networkDialog.allowed')"
            :hint="tm('networkDialog.hint')"
            :rules="[domainFieldRules]"
            persistent-hint
            rows="4"
            variant="outlined"
          />
          <v-textarea
            v-model="draft.denied_domains"
            :label="tm('networkDialog.denied')"
            :rules="[domainFieldRules]"
            rows="4"
            variant="outlined"
          />
          <v-alert
            v-for="error in dialogErrors"
            :key="error"
            type="error"
            variant="tonal"
            density="compact"
            class="mt-2"
          >
            {{ error }}
          </v-alert>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="networkDialog = false">
            {{ tm('dialog.cancel') }}
          </v-btn>
          <v-btn
            color="primary"
            :disabled="
              dialogErrors.length > 0 || !canEditNetworkRules(dialogRole)
            "
            @click="saveNetworkDialog"
          >
            {{ tm('dialog.save') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="filesystemDialog" max-width="560">
      <v-card>
        <v-card-title>{{ tm('filesystemDialog.title') }}</v-card-title>
        <v-card-text>
          <v-textarea
            v-model="draft.deny_read"
            :label="tm('filesystemDialog.read')"
            :hint="tm('filesystemDialog.hint')"
            :rules="[pathFieldRules]"
            persistent-hint
            rows="4"
            variant="outlined"
          />
          <v-textarea
            v-model="draft.deny_write"
            :label="tm('filesystemDialog.write')"
            :rules="[pathFieldRules]"
            rows="4"
            variant="outlined"
          />
          <v-alert
            v-for="error in dialogErrors"
            :key="error"
            type="error"
            variant="tonal"
            density="compact"
            class="mt-2"
          >
            {{ error }}
          </v-alert>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="filesystemDialog = false">
            {{ tm('dialog.cancel') }}
          </v-btn>
          <v-btn
            color="primary"
            :disabled="dialogErrors.length > 0"
            @click="saveFilesystemDialog"
          >
            {{ tm('dialog.save') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>

    <v-dialog v-model="socketDialog" max-width="560">
      <v-card>
        <v-card-title>{{ tm('socketDialog.title') }}</v-card-title>
        <v-card-text>
          <v-alert
            v-if="policy(dialogRole, false).network.mode === 'off'"
            type="info"
            variant="tonal"
            density="compact"
          >
            {{ tm('socketDialog.offHint') }}
          </v-alert>
          <v-select
            v-model="draft.socket_mode"
            :items="socketModeItems"
            :label="tm('socketDialog.mode')"
            variant="outlined"
            density="compact"
          />
          <v-textarea
            v-if="isMacOS && draft.socket_mode === 'deny'"
            v-model="draft.allowed_paths"
            :label="tm('socketDialog.paths')"
            :hint="tm('socketDialog.macHint')"
            :rules="[socketPathFieldRules]"
            persistent-hint
            rows="3"
            variant="outlined"
          />
          <v-alert v-else type="info" variant="tonal" density="compact">
            {{ tm('socketDialog.linuxHint') }}
          </v-alert>
          <v-alert
            v-for="error in dialogErrors"
            :key="error"
            type="error"
            variant="tonal"
            density="compact"
            class="mt-2"
          >
            {{ error }}
          </v-alert>
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn variant="text" @click="socketDialog = false">
            {{ tm('dialog.cancel') }}
          </v-btn>
          <v-btn
            color="primary"
            :disabled="dialogErrors.length > 0"
            @click="saveSocketDialog"
          >
            {{ tm('dialog.save') }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script lang="ts">
import {
  type PermissionPolicy,
  isNativePolicy,
  requiresSandbox,
} from '@/utils/localPermissionRules';
import { logger } from '@/utils/logger';

export const localPermissionDefaults: Record<
  'member' | 'admin',
  PermissionPolicy
> = {
  member: {
    filesystem_scope: 'workspace',
    allow_execution: false,
    network: {
      mode: 'off',
      allowed_domains: [],
      denied_domains: [],
      allow_private_network: false,
      allow_loopback: false,
    },
    filesystem: { deny_read: [], deny_write: [] },
    unix_sockets: { mode: 'deny', allowed_paths: [] },
  },
  admin: {
    filesystem_scope: 'host',
    allow_execution: true,
    network: {
      mode: 'unrestricted',
      allowed_domains: [],
      denied_domains: [],
      allow_private_network: true,
      allow_loopback: true,
    },
    filesystem: { deny_read: [], deny_write: [] },
    unix_sockets: { mode: 'allow_all', allowed_paths: [] },
  },
};
</script>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue';
import type { PropType } from 'vue';
import { useModuleI18n } from '@/i18n/composables';
import { statsApi } from '@/api/v1';
import type { RuntimeInfo } from '@/api/v1';
import ListConfigItem from './ListConfigItem.vue';
import {
  MAX_DOMAIN_RULES,
  MAX_PATH_RULES,
  MAX_UNIX_PATHS,
  boundedErrors,
  normalizePolicy,
  normalizeRules,
  parseRuleLines,
  validateDomainRule,
  validatePathRule,
  validateUnixPathRule,
} from '@/utils/localPermissionRules';

type PermissionRole = 'member' | 'admin';
type PermissionModelValue = Partial<
  Record<PermissionRole, Partial<PermissionPolicy>>
>;
type ShellFilterMode = 'blocklist' | 'allowlist' | 'none';
type ShellListKey = 'shell_command_blocklist' | 'shell_command_allowlist';
interface ShellFilterState {
  mode: ShellFilterMode;
  key: ShellListKey;
  invalid: boolean;
  invalidMode: boolean;
  repairs: Partial<Record<ShellListKey, string[]>>;
  invalidInactiveLists: {
    key: ShellListKey;
    mode: 'blocklist' | 'allowlist';
    entries: string[];
  }[];
  entries: string[];
  title: string;
}

const props = defineProps({
  defaultBlocklist: {
    type: Array as PropType<string[]>,
    default: () => [],
  },
  modelValue: {
    type: Object as PropType<PermissionModelValue>,
    default: () => ({}),
  },
});

const emit = defineEmits(['update:modelValue']);
const { tm } = useModuleI18n(
  'features/config-metadata.ai_group.agent_computer_use.local_permissions',
);
const runtime = ref<RuntimeInfo | null>(null);
const runtimeLoading = ref(true);
const networkDialog = ref(false);
const filesystemDialog = ref(false);
const socketDialog = ref(false);
const dialogRole = ref<PermissionRole>('member');
const dialogErrors = ref<string[]>([]);
const draft = reactive<{
  allowed_domains: string;
  denied_domains: string;
  allow_private_network: boolean;
  allow_loopback: boolean;
  deny_read: string;
  deny_write: string;
  socket_mode: 'deny' | 'allow_all';
  allowed_paths: string;
}>({
  allowed_domains: '',
  denied_domains: '',
  allow_private_network: false,
  allow_loopback: false,
  deny_read: '',
  deny_write: '',
  socket_mode: 'deny',
  allowed_paths: '',
});
const roles: PermissionRole[] = ['member', 'admin'];
const defaults = computed(() => localPermissionDefaults);
const shellModeValues: ShellFilterMode[] = ['blocklist', 'allowlist', 'none'];
const shellModes = computed(() =>
  shellModeValues.map((value) => ({
    title: tm(`shellModes.${value}`),
    value,
  })),
);
const shellFilters = computed<Record<PermissionRole, ShellFilterState>>(() => {
  const result = {} as Record<PermissionRole, ShellFilterState>;
  for (const role of roles) {
    const current = policy(role, false);
    const selected = current.shell_command_mode ?? 'blocklist';
    const listDefaults: Record<'blocklist' | 'allowlist', string[]> = {
      blocklist: props.defaultBlocklist ?? [],
      allowlist: [],
    };
    const validMode = (shellModeValues as string[]).includes(selected);
    const invalidMode = !validMode;
    const repairs: Partial<Record<ShellListKey, string[]>> = {};
    const invalidInactiveLists: ShellFilterState['invalidInactiveLists'] = [];
    for (const name of ['blocklist', 'allowlist'] as const) {
      const key = `shell_command_${name}` as ShellListKey;
      const list = current[key];
      if (list === undefined) continue;
      const entries = Array.isArray(list)
        ? list.filter(
            (item): item is string =>
              typeof item === 'string' && item.trim().length > 0,
          )
        : [];
      if (Array.isArray(list) && entries.length === list.length) continue;
      if (name === selected || (invalidMode && name === 'blocklist')) {
        repairs[key] = listDefaults[name];
      } else {
        invalidInactiveLists.push({
          key,
          mode: name,
          entries: entries.length ? entries : listDefaults[name],
        });
      }
    }
    const selectedKey = `shell_command_${selected}` as ShellListKey;
    const invalid = invalidMode || selectedKey in repairs;
    const mode: ShellFilterMode = invalidMode
      ? 'blocklist'
      : (selected as ShellFilterMode);
    const key = `shell_command_${mode}` as ShellListKey;
    const activeList = current[key];
    const savedEntries = Array.isArray(activeList)
      ? activeList.filter(
          (item): item is string =>
            typeof item === 'string' && item.trim().length > 0,
        )
      : [];
    let entries: string[];
    if (invalidMode) {
      entries = [];
    } else if (Array.isArray(activeList)) {
      entries = savedEntries;
    } else if (mode === 'none') {
      entries = [];
    } else {
      entries = listDefaults[mode];
    }
    result[role] = {
      mode,
      key,
      invalid,
      invalidMode,
      repairs,
      invalidInactiveLists,
      entries,
      title: tm('shellTitle', {
        role: tm(`roles.${role}`),
        mode: tm(`shellModes.${mode}`),
      }),
    };
  }
  return result;
});

const platform = computed(() => runtime.value?.os || '');
const isLinux = computed(() => platform.value === 'linux');
const isMacOS = computed(() => platform.value === 'darwin');
// The runtime reports `platform.system().lower()`, so Windows arrives as
// "windows"; "win32" stays accepted because saved snapshots may use it.
const isWindows = computed(
  () => platform.value === 'windows' || platform.value === 'win32',
);
const unsupported = computed(
  () => runtime.value?.sandbox?.status === 'unsupported',
);
const sandboxUnavailable = computed(() => {
  const status = runtime.value?.sandbox?.status;
  return status === 'missing' || status === 'unavailable';
});
const isolationUnavailable = computed(
  () => unsupported.value || sandboxUnavailable.value,
);
const windowsSandbox = computed(
  () => runtime.value?.sandbox?.backend === 'appcontainer',
);
const sandboxBackendLabels: Record<string, string> = {
  seatbelt: 'Seatbelt',
  bubblewrap: 'bubblewrap',
  appcontainer: 'AppContainer',
};
const sandboxDependencyLabels: Record<string, string> = {
  seatbelt: 'sandbox-exec',
  bubblewrap: 'bwrap',
  appcontainer: 'AppContainer',
};
const sandboxBackendLabel = computed(() => {
  const backend = runtime.value?.sandbox?.backend;
  return backend ? (sandboxBackendLabels[backend] ?? backend) : '';
});
const sandboxDependencyLabel = computed(() => {
  const backend = runtime.value?.sandbox?.backend;
  return backend ? (sandboxDependencyLabels[backend] ?? backend) : '';
});
const executionUnavailableHint = computed(() => {
  const current = runtime.value;
  if (!isolationUnavailable.value || !current) return '';
  if (windowsSandbox.value && sandboxUnavailable.value) {
    return tm('runtime.windowsSetupHint');
  }
  return tm(`runtime.executionUnavailable.${current.sandbox.status}`, {
    backend: sandboxBackendLabel.value,
    dependency: sandboxDependencyLabel.value,
  });
});
const isolationFailureReason = computed(() => {
  const current = runtime.value;
  if (!isolationUnavailable.value || !current) return '';
  const reason = tm(`runtime.isolationFailure.${current.sandbox.status}`, {
    backend: sandboxBackendLabel.value,
    dependency: sandboxDependencyLabel.value,
  });
  return current.sandbox.error ? `${reason} ${current.sandbox.error}` : reason;
});
const isolationUnavailableAlert = computed(() => {
  const current = runtime.value;
  if (!isolationUnavailable.value || !current) return '';
  if (windowsSandbox.value && sandboxUnavailable.value) {
    return tm('runtime.windowsSetupHint');
  }
  const reason = tm(`runtime.isolationFailure.${current.sandbox.status}`, {
    backend: sandboxBackendLabel.value,
    dependency: sandboxDependencyLabel.value,
  });
  return tm('runtime.isolationUnavailableNotice', { reason });
});
const networkAlwaysOnHint = computed(() =>
  isolationUnavailable.value
    ? tm('isolationUnavailableNetworkHint')
    : tm('windowsHostNetworkHint'),
);
// Windows AppContainer isolation only supports workspace scope; host scope
// keeps networking on because a host-access, network-off policy is invalid.
// While local isolation is unavailable, network control is locked too.
function networkAlwaysOn(role: PermissionRole): boolean {
  const effective = policy(role);
  if (!effective.allow_execution || effective.network.mode === 'off') {
    return false;
  }
  return (
    isolationUnavailable.value ||
    (isWindows.value && effective.filesystem_scope === 'host')
  );
}
const networkModeItems = computed(() => [
  { title: tm('modes.off'), value: 'off' },
  { title: tm('modes.allowlist'), value: 'allowlist' },
  { title: tm('modes.unrestricted'), value: 'unrestricted' },
]);
const socketModeItems = computed(() => [
  { title: tm('sockets.deny'), value: 'deny' },
  { title: tm('sockets.allowAll'), value: 'allow_all' },
]);
const scopeItems = computed(() => [
  { title: tm('modes.none'), value: 'none' },
  { title: tm('scopes.workspace'), value: 'workspace' },
  { title: tm('scopes.host'), value: 'host' },
]);

onMounted(async () => {
  try {
    const response = await statsApi.version();
    runtime.value = response.data?.data?.runtime ?? null;
  } catch (error) {
    logger.warn('Failed to load runtime information:', error);
  } finally {
    runtimeLoading.value = false;
  }
});

function policy(role: PermissionRole, applyRuntime = true): PermissionPolicy {
  const resolved = normalizePolicy(
    props.modelValue?.[role],
    defaults.value[role],
  );
  if (applyRuntime && isolationUnavailable.value && requiresSandbox(resolved)) {
    return {
      ...resolved,
      allow_execution: false,
      network: { ...resolved.network, mode: 'off' },
      unix_sockets: {
        ...resolved.unix_sockets,
        mode: 'deny',
        allowed_paths: [],
      },
    };
  }
  return resolved;
}

function updatePermission(
  role: PermissionRole,
  changes: Partial<PermissionPolicy>,
): void {
  const current = normalizePolicy(
    props.modelValue?.[role],
    defaults.value[role],
  );
  // Repair malformed Shell lists only when the user confirms a filter change.
  const repairs =
    'shell_command_mode' in changes ? shellFilters.value[role].repairs : {};
  const updated = normalizePolicy(
    {
      ...current,
      ...repairs,
      ...changes,
      network: { ...current.network, ...(changes.network || {}) },
      filesystem: { ...current.filesystem, ...(changes.filesystem || {}) },
      unix_sockets: {
        ...current.unix_sockets,
        ...(changes.unix_sockets || {}),
      },
    },
    defaults.value[role],
  );
  if (
    isolationUnavailable.value &&
    changes.allow_execution === true &&
    updated.filesystem_scope === 'host'
  ) {
    // Enabling execution on a host-scoped policy while isolation is
    // unavailable selects the complete native execution tuple.
    updated.network = {
      ...updated.network,
      mode: 'unrestricted',
      allowed_domains: [],
      denied_domains: [],
      allow_private_network: true,
      allow_loopback: true,
    };
    updated.filesystem = { deny_read: [], deny_write: [] };
    updated.unix_sockets = { mode: 'allow_all', allowed_paths: [] };
  }
  if (
    isWindows.value &&
    updated.filesystem_scope === 'host' &&
    updated.allow_execution &&
    updated.network.mode === 'off'
  ) {
    updated.network = { ...updated.network, mode: 'unrestricted' };
  }
  emit('update:modelValue', {
    ...(props.modelValue || {}),
    [role]: updated,
  });
}

function shellListChanges(
  key: ShellListKey,
  entries: string[],
): Partial<PermissionPolicy> {
  return key === 'shell_command_blocklist'
    ? { shell_command_blocklist: entries }
    : { shell_command_allowlist: entries };
}

function updateShellMode(role: PermissionRole, mode: string): void {
  updatePermission(role, { shell_command_mode: mode });
}

function updateShellList(role: PermissionRole, entries: string[]): void {
  const filter = shellFilters.value[role];
  updatePermission(role, {
    shell_command_mode: filter.mode,
    ...shellListChanges(filter.key, entries),
  });
}

function updateShellInactiveList(
  role: PermissionRole,
  key: ShellListKey,
  entries: string[],
): void {
  updatePermission(role, shellListChanges(key, entries));
}

function fillDraft(role: PermissionRole): void {
  const current = policy(role, false);
  draft.allowed_domains = current.network.allowed_domains.join('\n');
  draft.denied_domains = current.network.denied_domains.join('\n');
  draft.allow_private_network = current.network.allow_private_network;
  draft.allow_loopback = current.network.allow_loopback;
  draft.deny_read = current.filesystem.deny_read.join('\n');
  draft.deny_write = current.filesystem.deny_write.join('\n');
  draft.socket_mode = current.unix_sockets.mode;
  draft.allowed_paths = current.unix_sockets.allowed_paths.join('\n');
  dialogErrors.value = [];
}

function domainFieldRules(value: string): true | string {
  const result = normalizeRules(
    parseRuleLines(value),
    validateDomainRule,
    MAX_DOMAIN_RULES,
  );
  return result.errors[0] ?? true;
}

function pathFieldRules(value: string): true | string {
  const result = normalizeRules(
    parseRuleLines(value),
    (rule) => validatePathRule(rule, platform.value),
    MAX_PATH_RULES,
  );
  return result.errors[0] ?? true;
}

function socketPathFieldRules(value: string): true | string {
  if (!isMacOS.value) return true;
  const result = normalizeRules(
    parseRuleLines(value),
    (rule) => validateUnixPathRule(rule, platform.value),
    MAX_UNIX_PATHS,
  );
  return result.errors[0] ?? true;
}

function canEditNetworkRules(role: PermissionRole): boolean {
  return (
    !permissionLocks.value[role].network &&
    Boolean(runtime.value) &&
    policy(role, false).allow_execution &&
    policy(role, false).network.mode !== 'off'
  );
}

function openNetworkDialog(role: PermissionRole): void {
  if (!canEditNetworkRules(role)) return;
  dialogRole.value = role;
  fillDraft(role);
  validateNetworkDraft();
  networkDialog.value = true;
}

function openFilesystemDialog(role: PermissionRole): void {
  dialogRole.value = role;
  fillDraft(role);
  validateFilesystemDraft();
  filesystemDialog.value = true;
}

function openSocketDialog(role: PermissionRole): void {
  dialogRole.value = role;
  fillDraft(role);
  validateSocketDraft();
  socketDialog.value = true;
}

function validateNetworkDraft(): void {
  const errors: string[] = [];
  const allowed = normalizeRules(
    parseRuleLines(draft.allowed_domains),
    validateDomainRule,
    MAX_DOMAIN_RULES,
  );
  const denied = normalizeRules(
    parseRuleLines(draft.denied_domains),
    validateDomainRule,
    MAX_DOMAIN_RULES,
  );
  errors.push(...allowed.errors, ...denied.errors);
  dialogErrors.value = boundedErrors(errors);
}

function validateFilesystemDraft(): void {
  const options = { platform: platform.value };
  const read = normalizeRules(
    parseRuleLines(draft.deny_read),
    (rule) => validatePathRule(rule, options.platform),
    MAX_PATH_RULES,
  );
  const write = normalizeRules(
    parseRuleLines(draft.deny_write),
    (rule) => validatePathRule(rule, options.platform),
    MAX_PATH_RULES,
  );
  dialogErrors.value = boundedErrors([...read.errors, ...write.errors]);
}

function validateSocketDraft(): void {
  if (!isMacOS.value) {
    dialogErrors.value = [];
    return;
  }
  const paths = normalizeRules(
    parseRuleLines(draft.allowed_paths),
    (rule) => validateUnixPathRule(rule, platform.value),
    MAX_UNIX_PATHS,
  );
  dialogErrors.value = boundedErrors(paths.errors);
}

function saveNetworkDialog(): void {
  if (permissionLocks.value[dialogRole.value].network) return;
  validateNetworkDraft();
  if (dialogErrors.value.length > 0) return;
  updatePermission(dialogRole.value, {
    network: {
      ...policy(dialogRole.value, false).network,
      allowed_domains: parseRuleLines(draft.allowed_domains),
      denied_domains: parseRuleLines(draft.denied_domains),
      allow_private_network: draft.allow_private_network,
      allow_loopback: draft.allow_loopback,
    },
  });
  networkDialog.value = false;
}

function saveFilesystemDialog(): void {
  validateFilesystemDraft();
  if (dialogErrors.value.length > 0) return;
  updatePermission(dialogRole.value, {
    filesystem: {
      deny_read: parseRuleLines(draft.deny_read),
      deny_write: parseRuleLines(draft.deny_write),
    },
  });
  filesystemDialog.value = false;
}

function saveSocketDialog(): void {
  validateSocketDraft();
  if (dialogErrors.value.length > 0) return;
  updatePermission(dialogRole.value, {
    unix_sockets: {
      mode: draft.socket_mode,
      allowed_paths: isMacOS.value ? parseRuleLines(draft.allowed_paths) : [],
    },
  });
  socketDialog.value = false;
}

const executionBlockedRoles = computed(() =>
  roles.filter(
    (role) =>
      isolationUnavailable.value &&
      policy(role, false).allow_execution &&
      requiresSandbox(policy(role, false)),
  ),
);
const hasNativePolicy = computed(() =>
  roles.some((role) => isNativePolicy(policy(role, false))),
);
const hasDenyGlob = computed(() =>
  roles.some((role) =>
    [
      ...policy(role, false).filesystem.deny_read,
      ...policy(role, false).filesystem.deny_write,
    ].some((rule) => /[*?[]/.test(rule)),
  ),
);
const permissionLocks = computed(() =>
  Object.fromEntries(
    roles.map((role) => {
      const current = policy(role, false);
      return [
        role,
        {
          execution:
            !runtime.value ||
            current.filesystem_scope === 'none' ||
            (isolationUnavailable.value &&
              current.filesystem_scope === 'workspace' &&
              !current.allow_execution),
          network:
            !runtime.value ||
            !current.allow_execution ||
            isolationUnavailable.value ||
            (isWindows.value && current.filesystem_scope === 'host'),
        },
      ];
    }),
  ),
);
const memberHasElevatedAccess = computed(() => {
  const member = policy('member');
  return member.network.mode !== 'off' || member.filesystem_scope === 'host';
});
</script>

<style scoped>
.local-permission-matrix {
  container-type: inline-size;
  display: grid;
  gap: 12px;
  width: 100%;
  min-width: 0;
  padding-top: 12px;
}
.permission-table {
  min-width: 0;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.16);
  border-radius: 8px;
}
.permission-table :deep(table) {
  table-layout: fixed;
}
.permission-table :deep(.v-table__wrapper :is(th, td)) {
  padding: 8px 6px;
  overflow-wrap: break-word;
  text-align: center;
}
.permission-table :deep(thead th) {
  background: rgba(var(--v-theme-on-surface), 0.035);
  font-size: 0.8125rem;
  line-height: 1.35;
  text-wrap: balance;
}
.permission-table :deep(th:first-child) {
  width: 19%;
  text-align: left;
}
.permission-table .shell-column {
  width: 28%;
}
.permission-table :deep(thead th:last-child) {
  width: 23%;
}
.shell-controls {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}
.shell-select {
  flex: 1 1 auto;
  min-width: 0;
}
.permission-table :deep(.v-select .v-field) {
  --v-field-padding-start: 8px;
  --v-field-padding-end: 0px;
}
.permission-table :deep(.v-select .v-field--appended) {
  padding-inline-end: 4px;
}
.permission-table :deep(.v-select .v-select__menu-icon) {
  margin-inline-start: 0;
}
.permission-table :deep(.v-select__selection-text) {
  font-size: 0.8125rem;
  line-height: 1.35;
  letter-spacing: normal;
  white-space: normal;
  overflow-wrap: break-word;
}
.execution-cell,
.network-cell,
.filesystem-cell {
  display: grid;
  gap: 2px;
  justify-items: start;
}
.execution-cell {
  grid-auto-flow: column;
  align-items: center;
}
.scope-help {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  cursor: help;
}
.permission-note {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-height: 28px;
  padding: 2px 8px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.16);
  border-radius: 6px;
  color: rgba(var(--v-theme-on-surface), 0.7);
  background: rgba(var(--v-theme-on-surface), 0.035);
  font-family: inherit;
  font-size: 0.75rem;
  font-weight: 500;
  line-height: 1.4;
  cursor: help;
}
.permission-note:hover {
  color: rgb(var(--v-theme-primary));
  background: rgba(var(--v-theme-primary), 0.1);
}
.permission-note:focus-visible {
  outline: 2px solid rgb(var(--v-theme-primary));
  outline-offset: 2px;
}
.isolation-alert :deep(.v-alert__content) {
  color: color-mix(
    in srgb,
    rgb(var(--v-theme-warning)) 45%,
    rgb(var(--v-theme-on-surface))
  );
}
.sandbox-diagnostics {
  font-size: 0.8125rem;
}
.sandbox-diagnostics summary {
  cursor: pointer;
  user-select: none;
  font-weight: 500;
}
.sandbox-diagnostics pre {
  margin: 8px 0 0;
  padding: 8px 10px;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 6px;
  background: rgba(var(--v-theme-on-surface), 0.04);
  color: rgba(var(--v-theme-on-surface), 0.87);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 0.75rem;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

@container (max-width: 615px) {
  .permission-table thead {
    display: none;
  }

  .permission-table tbody tr {
    display: grid;
  }

  .permission-table :deep(.v-table__wrapper th) {
    display: flex;
    align-items: center;
    width: 100%;
    background: rgba(var(--v-theme-on-surface), 0.035);
  }

  .permission-table :deep(.v-table__wrapper td) {
    display: grid;
    grid-template-columns: 1fr minmax(0, 64%);
    align-items: center;
    gap: 8px;
    height: auto;
    text-align: left;
  }

  .permission-table td::before {
    content: attr(data-label);
  }

  .shell-controls {
    gap: 8px;
  }
}
</style>
