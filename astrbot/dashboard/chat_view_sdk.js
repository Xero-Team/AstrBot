(() => {
  'use strict';

  const PROTOCOL = 'astrbot.chat-view';
  const VERSION = 1;
  const MAX_PENDING = 8;
  const MAX_JSON_BYTES = 64 * 1024;
  const REQUEST_TIMEOUT_MS = 150_000;
  const encoder = new TextEncoder();
  const fragment = new URLSearchParams(location.hash.slice(1));
  const instanceId = fragment.get('instance');
  const nonce = fragment.get('channel');
  let port = null;
  let context = null;
  let disposed = false;
  const pending = new Map();
  const listeners = new Set();
  let resolveReady;
  let rejectReady;
  const readyPromise = new Promise((resolve, reject) => {
    resolveReady = resolve;
    rejectReady = reject;
  });

  const exactKeys = (value, keys) => {
    if (!value || typeof value !== 'object' || Array.isArray(value))
      return false;
    const actual = Object.keys(value).sort();
    const expected = [...keys].sort();
    return (
      actual.length === expected.length &&
      actual.every((key, index) => key === expected[index])
    );
  };

  const messageSize = (value) => {
    try {
      return encoder.encode(JSON.stringify(value)).length;
    } catch {
      return Number.POSITIVE_INFINITY;
    }
  };

  const publicError = (value) => {
    const error = new Error(
      typeof value?.message === 'string'
        ? value.message
        : 'View action failed',
    );
    Object.defineProperties(error, {
      code: {
        value: typeof value?.code === 'string' ? value.code : 'ACTION_FAILED',
        enumerable: true,
      },
      retryable: { value: value?.retryable === true, enumerable: true },
    });
    return error;
  };

  const validContext = (value) =>
    exactKeys(value, [
      'protocol_version',
      'view_id',
      'instance_id',
      'plugin_name',
      'plugin_display_name',
      'view_name',
      'title',
      'revision',
      'data',
      'text',
      'expires_at',
      'locale',
      'theme',
      'actions',
    ]) &&
    value.protocol_version === VERSION &&
    value.instance_id === instanceId &&
    typeof value.view_id === 'string' &&
    typeof value.plugin_name === 'string' &&
    typeof value.plugin_display_name === 'string' &&
    typeof value.view_name === 'string' &&
    typeof value.title === 'string' &&
    Number.isInteger(value.revision) &&
    value.revision >= 1 &&
    value.data !== null &&
    typeof value.data === 'object' &&
    !Array.isArray(value.data) &&
    typeof value.text === 'string' &&
    typeof value.expires_at === 'string' &&
    typeof value.locale === 'string' &&
    exactKeys(value.theme, ['mode', 'is_dark', 'primary', 'secondary']) &&
    typeof value.theme.mode === 'string' &&
    typeof value.theme.is_dark === 'boolean' &&
    typeof value.theme.primary === 'string' &&
    typeof value.theme.secondary === 'string' &&
    Array.isArray(value.actions) &&
    value.actions.every((item) => typeof item === 'string');

  const validPublicError = (value) => {
    const keys = Object.keys(value ?? {}).sort();
    const allowed = ['code', 'message', 'retryable'];
    return (
      value &&
      typeof value === 'object' &&
      keys.every((key) => allowed.includes(key)) &&
      keys.includes('code') &&
      keys.includes('message') &&
      typeof value.code === 'string' &&
      typeof value.message === 'string'
    );
  };

  const rejectAll = (error) => {
    for (const [requestId, item] of pending) {
      clearTimeout(item.timer);
      item.reject(error);
      pending.delete(requestId);
    }
  };

  const close = (reason, notifyHost) => {
    if (disposed) return;
    disposed = true;
    if (notifyHost && port) {
      port.postMessage({
        protocol_version: VERSION,
        instance_id: instanceId,
        kind: 'dispose',
      });
    }
    const error = publicError({
      code: 'disposed',
      message: reason,
      retryable: false,
    });
    rejectAll(error);
    rejectReady(error);
    listeners.clear();
    if (port) port.close();
    port = null;
  };

  const applySnapshot = (snapshot) => {
    if (
      !snapshot ||
      typeof snapshot !== 'object' ||
      !Number.isInteger(snapshot.revision) ||
      !snapshot.data ||
      typeof snapshot.data !== 'object'
    ) {
      return;
    }
    if (!context || snapshot.revision < context.revision) return;
    context = {
      ...context,
      data: snapshot.data,
      revision: snapshot.revision,
    };
    for (const listener of listeners) {
      try {
        listener(context);
      } catch {
        // A view listener must not break the host protocol.
      }
    }
  };

  const handlePortMessage = (event) => {
    const message = event.data;
    if (
      !message ||
      typeof message !== 'object' ||
      message.protocol_version !== VERSION ||
      message.instance_id !== instanceId
    ) {
      close('Protocol error', false);
      return;
    }
    if (message.kind === 'context') {
      if (
        !exactKeys(message, [
          'protocol_version',
          'instance_id',
          'kind',
          'context',
        ]) ||
        !validContext(message.context)
      ) {
        close('Protocol error', false);
        return;
      }
      context = message.context;
      resolveReady(context);
      for (const listener of listeners) {
        try {
          listener(context);
        } catch {
          // A view listener must not break the host protocol.
        }
      }
      return;
    }
    if (message.kind === 'action_result') {
      if (
        !exactKeys(message, [
          'protocol_version',
          'instance_id',
          'kind',
          'request_id',
          'ok',
          'receipt',
          'error',
        ])
      ) {
        close('Protocol error', false);
        return;
      }
      const item = pending.get(message.request_id);
      if (!item) return;
      pending.delete(message.request_id);
      clearTimeout(item.timer);
      const receipt =
        message.receipt && typeof message.receipt === 'object'
          ? message.receipt
          : {};
      if (receipt.snapshot) applySnapshot(receipt.snapshot);
      if (message.ok === true) {
        item.resolve(receipt);
      } else {
        const failure =
          message.error && typeof message.error === 'object'
            ? message.error
            : message.receipt?.error;
        item.reject(
          publicError(
            failure && validPublicError(failure)
              ? failure
              : {
                  code: 'ACTION_FAILED',
                  message: 'View action failed',
                  retryable: false,
                },
          ),
        );
      }
      return;
    }
    if (message.kind === 'dispose') {
      close('View disposed by host', false);
      return;
    }
    close('Protocol error', false);
  };

  const connect = (event) => {
    const message = event.data;
    if (
      event.source !== window.parent ||
      !exactKeys(message, [
        'protocol',
        'version',
        'kind',
        'instance_id',
        'nonce',
      ]) ||
      message.protocol !== PROTOCOL ||
      message.version !== VERSION ||
      message.kind !== 'connect' ||
      message.instance_id !== instanceId ||
      message.nonce !== nonce ||
      event.ports.length !== 1
    ) {
      return;
    }
    window.removeEventListener('message', connect);
    try {
      history.replaceState(null, '', `${location.pathname}${location.search}`);
    } catch {
      close('Protocol error', false);
      return;
    }
    port = event.ports[0];
    port.addEventListener('message', handlePortMessage);
    port.start();
  };

  const invoke = (actionId, data) => {
    if (disposed || !port || !context) {
      return Promise.reject(
        publicError({
          code: 'not_ready',
          message: 'View is not ready',
          retryable: true,
        }),
      );
    }
    if (typeof actionId !== 'string' || pending.size >= MAX_PENDING) {
      return Promise.reject(
        publicError({
          code: 'request_rejected',
          message: 'View action rejected',
          retryable: false,
        }),
      );
    }
    const requestId = crypto.randomUUID();
    const message = {
      protocol_version: VERSION,
      instance_id: instanceId,
      kind: 'action',
      request_id: requestId,
      action_id: actionId,
      data: data ?? null,
    };
    if (messageSize(message) > MAX_JSON_BYTES) {
      return Promise.reject(
        publicError({
          code: 'INVALID_INPUT',
          message: 'View action input is too large',
          retryable: false,
        }),
      );
    }
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (!pending.delete(requestId)) return;
        reject(
          publicError({
            code: 'ACTION_OUTCOME_UNKNOWN',
            message: 'View action timed out',
            retryable: true,
          }),
        );
      }, REQUEST_TIMEOUT_MS);
      pending.set(requestId, { resolve, reject, timer });
      try {
        port.postMessage(message);
      } catch {
        pending.delete(requestId);
        clearTimeout(timer);
        reject(
          publicError({
            code: 'ACTION_FAILED',
            message: 'View action could not be sent',
            retryable: false,
          }),
        );
      }
    });
  };

  const api = Object.freeze({
    ready: () => readyPromise,
    getContext: () => context,
    invoke,
    onUpdate: (listener) => {
      if (typeof listener !== 'function')
        throw new TypeError('listener must be a function');
      listeners.add(listener);
      if (context !== null) listener(context);
      return () => listeners.delete(listener);
    },
    dispose: () => close('View disposed', true),
  });

  Object.defineProperty(window, 'AstrBotChatView', {
    value: api,
    writable: false,
    configurable: false,
    enumerable: true,
  });

  if (!instanceId || !nonce) {
    close('Protocol error', false);
    return;
  }
  window.addEventListener('message', connect);
  window.parent.postMessage(
    {
      protocol: PROTOCOL,
      version: VERSION,
      kind: 'ready',
      instance_id: instanceId,
      nonce,
    },
    '*',
  );
})();
