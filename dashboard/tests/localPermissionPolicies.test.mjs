import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import ts from 'typescript';
import { computed, reactive, ref, shallowReactive } from 'vue';
import { parse } from 'vue/compiler-sfc';

function toJavaScript(source, moduleKind = ts.ModuleKind.CommonJS) {
  return ts.transpileModule(source, {
    compilerOptions: {
      target: ts.ScriptTarget.ES2022,
      module: moduleKind,
    },
  }).outputText;
}

function loadRules() {
  const source = readFileSync(
    new URL('../src/utils/localPermissionRules.ts', import.meta.url),
    'utf8',
  );
  const module = { exports: {} };
  const wrapper = new Function('module', 'exports', toJavaScript(source));
  wrapper(module, module.exports);
  return module.exports;
}

const rules = loadRules();
const importBlock = /^import[\s\S]*?from\s+['"][^'"]+['"];\s*$/gm;

function setup(status, modelValue = {}, os = 'linux') {
  const source = readFileSync(
    new URL(
      '../src/components/shared/LocalPermissionMatrix.vue',
      import.meta.url,
    ),
    'utf8',
  );
  const { descriptor } = parse(source);
  const props = shallowReactive({ modelValue, defaultBlocklist: ['default'] });
  let saved;
  const scope = vm.createContext({
    computed,
    reactive,
    ref,
    defineProps: () => props,
    defineEmits: () => (_event, value) => {
      saved = value;
      props.modelValue = value;
    },
    onMounted() {},
    useModuleI18n: () => ({ tm: (key) => key }),
    ...rules,
  });
  const script = toJavaScript(
    descriptor.script.content
      .replace('export const', 'const')
      .replace(importBlock, ''),
    ts.ModuleKind.None,
  );
  const setupScript = toJavaScript(
    descriptor.scriptSetup.content.replace(importBlock, ''),
    ts.ModuleKind.None,
  );
  const component = vm.runInContext(
    `${script}\n${setupScript}\n;({ policy, updatePermission, runtime, executionBlockedRoles, isolationFailureReason, permissionLocks, networkAlwaysOn, networkAlwaysOnHint, isolationUnavailableAlert, executionUnavailableHint, canEditNetworkRules, openNetworkDialog, saveNetworkDialog, networkDialog, dialogRole, draft, shellFilters })`,
    scope,
  );
  component.runtime.value = {
    os,
    sandbox: { status },
  };
  return {
    component,
    policy: (role) => JSON.parse(JSON.stringify(component.policy(role))),
    configured: (role) =>
      JSON.parse(JSON.stringify(component.policy(role, false))),
    saved: () => JSON.parse(JSON.stringify(saved)),
    hasSaved: () => saved !== undefined,
  };
}

const nativeAdmin = {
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
};

const restrictedMember = {
  filesystem_scope: 'workspace',
  allow_execution: true,
  network: {
    mode: 'off',
    allowed_domains: [],
    denied_domains: [],
    allow_private_network: false,
    allow_loopback: false,
  },
  filesystem: { deny_read: [], deny_write: [] },
  unix_sockets: { mode: 'deny', allowed_paths: [] },
};

test('default effective permissions are native admin and file-only member', () => {
  for (const status of ['detected', 'missing', 'unavailable', 'unsupported']) {
    const { policy } = setup(status);
    assert.equal(policy('member').allow_execution, false);
    assert.equal(policy('member').filesystem_scope, 'workspace');
    assert.equal(policy('member').network.mode, 'off');
    assert.deepEqual(policy('admin'), nativeAdmin);
  }
});

test('unavailable isolation disables restricted execution without changing saved policy', () => {
  for (const status of ['missing', 'unavailable', 'unsupported']) {
    const { component, policy, configured } = setup(status, {
      member: restrictedMember,
    });
    assert.deepEqual(policy('member'), {
      ...restrictedMember,
      allow_execution: false,
      network: { ...restrictedMember.network, mode: 'off' },
      unix_sockets: { ...restrictedMember.unix_sockets, mode: 'deny' },
    });
    assert.deepEqual(configured('member'), restrictedMember);
    assert.deepEqual(Array.from(component.executionBlockedRoles.value), [
      'member',
    ]);
    assert.equal(component.permissionLocks.value.member.execution, false);
    assert.equal(component.permissionLocks.value.member.network, true);
    assert.equal(component.networkAlwaysOn('member'), false);
    component.runtime.value.sandbox.error = 'Probe timed out';
    assert.match(component.isolationFailureReason.value, /Probe timed out/);
    component.runtime.value.sandbox.status = 'detected';
    assert.deepEqual(policy('member'), restrictedMember);
  }
});

test('unavailable isolation locks workspace execution and network control', () => {
  const { component } = setup('missing', {
    member: { ...restrictedMember, allow_execution: false },
    admin: nativeAdmin,
  });
  assert.equal(component.permissionLocks.value.member.execution, true);
  assert.equal(component.permissionLocks.value.member.network, true);
  assert.deepEqual(Array.from(component.executionBlockedRoles.value), []);
  assert.equal(component.networkAlwaysOn('member'), false);
  assert.equal(component.permissionLocks.value.admin.network, true);
  assert.equal(component.networkAlwaysOn('admin'), true);
  assert.equal(
    component.networkAlwaysOnHint.value,
    'isolationUnavailableNetworkHint',
  );
  assert.equal(
    component.isolationUnavailableAlert.value,
    'runtime.isolationUnavailableNotice',
  );
  assert.equal(
    component.executionUnavailableHint.value,
    'runtime.executionUnavailable.missing',
  );
});

test('windows host scope keeps networking locked with isolation detected', () => {
  const { component } = setup('detected', { admin: nativeAdmin }, 'windows');
  assert.equal(component.permissionLocks.value.admin.network, true);
  assert.equal(component.networkAlwaysOn('admin'), true);
  assert.equal(component.networkAlwaysOnHint.value, 'windowsHostNetworkHint');
});

test('enabling host execution while isolation is unavailable selects the native network tuple', () => {
  const { component, saved } = setup('unavailable', {
    member: { ...restrictedMember, allow_execution: false },
  });
  component.updatePermission('member', { filesystem_scope: 'host' });
  component.updatePermission('member', { allow_execution: true });
  assert.equal(saved().member.allow_execution, true);
  assert.equal(saved().member.network.mode, 'unrestricted');
  assert.equal(saved().member.network.allow_private_network, true);
  assert.equal(saved().member.network.allow_loopback, true);
  assert.equal(saved().member.unix_sockets.mode, 'allow_all');
});

test('host execution grant clears sandbox-only rules while isolation is unavailable', () => {
  const blockedHost = {
    ...restrictedMember,
    filesystem_scope: 'host',
    allow_execution: false,
    network: {
      ...restrictedMember.network,
      mode: 'unrestricted',
      allowed_domains: ['allowed.example'],
      denied_domains: ['blocked.example'],
      allow_private_network: true,
      allow_loopback: true,
    },
    filesystem: { deny_read: ['/etc/secret'], deny_write: ['/var/tmp'] },
    unix_sockets: { mode: 'deny', allowed_paths: ['/tmp/agent.sock'] },
  };
  const { component, policy, configured, saved } = setup('unavailable', {
    member: blockedHost,
  });
  assert.equal(policy('member').allow_execution, false);
  component.updatePermission('member', { allow_execution: true });
  assert.equal(saved().member.allow_execution, true);
  assert.deepEqual(saved().member.network, {
    mode: 'unrestricted',
    allowed_domains: [],
    denied_domains: [],
    allow_private_network: true,
    allow_loopback: true,
  });
  assert.deepEqual(saved().member.filesystem, {
    deny_read: [],
    deny_write: [],
  });
  assert.deepEqual(saved().member.unix_sockets, {
    mode: 'allow_all',
    allowed_paths: [],
  });
  assert.deepEqual(configured('member'), saved().member);
  assert.equal(policy('member').allow_execution, true);
});

test('network rules stay locked while the network control is locked', () => {
  const { component, hasSaved } = setup('missing', { admin: nativeAdmin });
  assert.equal(component.canEditNetworkRules('admin'), false);
  component.openNetworkDialog('admin');
  assert.equal(component.networkDialog.value, false);
  component.dialogRole.value = 'admin';
  component.draft.allowed_domains = 'example.com';
  component.saveNetworkDialog();
  assert.equal(hasSaved(), false);

  const detected = setup('detected', { admin: nativeAdmin });
  assert.equal(detected.component.canEditNetworkRules('admin'), true);
});

test('native policy bypasses unavailable isolation because it needs no sandbox', () => {
  for (const status of ['missing', 'unavailable', 'unsupported']) {
    const { policy } = setup(status, { admin: nativeAdmin });
    assert.deepEqual(policy('admin'), nativeAdmin);
  }
});

test('a saved execution grant can be unchecked while isolation is unavailable', () => {
  const { component, saved } = setup('unavailable', {
    member: restrictedMember,
  });
  component.updatePermission('member', { allow_execution: false });
  assert.equal(saved().member.allow_execution, false);
  assert.equal(saved().member.network.mode, 'off');
});

test('editing one role does not overwrite another role', () => {
  const { component, saved } = setup('detected', {
    member: restrictedMember,
    admin: nativeAdmin,
  });
  component.updatePermission('member', { filesystem_scope: 'host' });
  assert.deepEqual(saved().admin, nativeAdmin);
  assert.equal(saved().member.filesystem_scope, 'host');
  assert.equal(saved().member.network.mode, 'off');
});

test('enabling execution while isolation is unavailable keeps the grant so the native tuple can be completed', () => {
  const { component, saved } = setup('unavailable', {
    member: { ...restrictedMember, allow_execution: false },
  });
  component.updatePermission('member', { allow_execution: true });
  assert.equal(saved().member.allow_execution, true);
  assert.equal(saved().member.network.mode, 'off');
  component.updatePermission('member', {
    allow_execution: true,
    filesystem_scope: 'host',
    network: {
      ...nativeAdmin.network,
    },
    unix_sockets: { mode: 'allow_all', allowed_paths: [] },
  });
  assert.equal(saved().member.allow_execution, true);
  assert.equal(saved().member.network.mode, 'unrestricted');
});

test('network off forces socket deny and execution off forces network off', () => {
  const { component, saved } = setup('detected', { admin: nativeAdmin });
  component.updatePermission('admin', {
    network: { ...nativeAdmin.network, mode: 'off' },
  });
  assert.equal(saved().admin.network.mode, 'off');
  assert.equal(saved().admin.unix_sockets.mode, 'deny');
  component.updatePermission('admin', { allow_execution: false });
  assert.equal(saved().admin.allow_execution, false);
  assert.equal(saved().admin.network.mode, 'off');
});

test('switching Shell filters and disabling execution preserve both roles’ lists', () => {
  const member = { shell_command_allowlist: ['pwd'] };
  const { component, saved } = setup('detected', {
    member,
    admin: {
      shell_command_blocklist: ['echo'],
      shell_command_allowlist: ['git status'],
    },
  });
  const filter = () => component.shellFilters.value.admin;
  assert.deepEqual(component.shellFilters.value.member.entries, ['default']);
  assert.deepEqual(filter().entries, ['echo']);
  component.updatePermission('admin', { shell_command_mode: 'allowlist' });
  assert.deepEqual(filter().entries, ['git status']);
  component.updatePermission('admin', { [filter().key]: ['pwd'] });
  component.updatePermission('admin', {
    shell_command_mode: 'none',
    allow_execution: false,
  });
  assert.ok(!('disabled' in filter()));
  assert.deepEqual(saved().admin.shell_command_allowlist, ['pwd']);
  assert.deepEqual(saved().admin.shell_command_blocklist, ['echo']);
  component.updatePermission('admin', {
    shell_command_allowlist: ['pwd', ' '],
  });
  assert.equal(filter().mode, 'none');
  const [inactive] = filter().invalidInactiveLists;
  assert.equal(inactive.key, 'shell_command_allowlist');
  assert.deepEqual(inactive.entries, ['pwd']);
  component.updatePermission('admin', { [inactive.key]: inactive.entries });
  assert.equal(filter().invalidInactiveLists.length, 0);
  assert.equal(saved().admin.shell_command_mode, 'none');
  assert.deepEqual(saved().admin.shell_command_blocklist, ['echo']);
  component.updatePermission('admin', {
    shell_command_mode: 'invalid',
    shell_command_allowlist: ['pwd', ' '],
  });
  assert.equal(filter().invalid, true);
  assert.equal(filter().invalidMode, true);
  assert.equal(filter().mode, 'blocklist');
  assert.equal(filter().entries.length, 0);
  const [inactiveWithInvalidMode] = filter().invalidInactiveLists;
  assert.equal(inactiveWithInvalidMode.key, 'shell_command_allowlist');
  assert.deepEqual(inactiveWithInvalidMode.entries, ['pwd']);
  component.updatePermission('admin', { shell_command_mode: 'blocklist' });
  assert.deepEqual(saved().admin.shell_command_allowlist, ['pwd', ' ']);
  component.updatePermission('admin', {
    shell_command_blocklist: ['echo', ' '],
  });
  assert.equal(filter().invalid, true);
  assert.equal(filter().invalidMode, false);
  assert.deepEqual(filter().entries, ['echo']);
  component.updatePermission('admin', { shell_command_blocklist: ['echo'] });
  assert.equal(filter().invalid, false);
  component.updatePermission('admin', { shell_command_mode: 'invalid' });
  component.updatePermission('admin', { shell_command_mode: 'allowlist' });
  assert.deepEqual(saved().admin.shell_command_allowlist, ['pwd', ' ']);
  component.runtime.value = {
    os: 'linux',
    sandbox: { status: 'missing' },
  };
  assert.equal(component.permissionLocks.value.member.execution, true);
  assert.ok(!('disabled' in component.shellFilters.value.member));
  component.runtime.value = null;
  assert.ok(!('disabled' in component.shellFilters.value.member));
  assert.ok(!('disabled' in filter()));
  assert.deepEqual(saved().member, member);
});

test('rule validators enforce domain, path and socket bounds', () => {
  assert.equal(rules.validateDomainRule('*.example.com:443'), null);
  assert.match(
    rules.validateDomainRule('example.com:70000'),
    /between 1 and 65535/,
  );
  assert.match(rules.validateDomainRule('bad_label.example.com'), /Malformed/);
  assert.equal(rules.validatePathRule('~/.ssh', 'linux'), null);
  assert.match(rules.validatePathRule('**/.env', 'linux'), /absolute|anchor/);
  assert.match(rules.validateUnixPathRule('/tmp/*.sock', 'darwin'), /literal/);
  const parsed = rules.normalizeRules(
    ['a.com', 'a.com', 'bad host'],
    rules.validateDomainRule,
    256,
  );
  assert.deepEqual(parsed.rules, ['a.com']);
  assert.equal(parsed.errors.length, 1);
});
