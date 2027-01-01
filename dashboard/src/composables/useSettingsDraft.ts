import { computed, ref, shallowRef, type Ref } from 'vue';

function getPath(source: unknown, path: string): unknown {
  let current = source;
  for (const key of path.split('.')) {
    if (current && typeof current === 'object' && key in current) {
      current = (current as Record<string, unknown>)[key];
    } else {
      return undefined;
    }
  }
  return current;
}

const REDACTED_SECRET_PLACEHOLDER = '__ASTRBOT_REDACTED__';

function equalValue(
  left: unknown,
  right: unknown,
  allowRedactedRight = false,
): boolean {
  if (allowRedactedRight && right === REDACTED_SECRET_PLACEHOLDER) {
    // Dashboard responses never return stored secrets, so a submitted secret
    // counts as applied whenever the server reports the redaction marker.
    return typeof left === 'string' && left.length > 0;
  }
  if (left === right) return true;
  if (
    typeof left !== 'object' ||
    typeof right !== 'object' ||
    left === null ||
    right === null
  ) {
    return false;
  }
  if (Array.isArray(left) || Array.isArray(right)) {
    return (
      Array.isArray(left) &&
      Array.isArray(right) &&
      left.length === right.length &&
      left.every((item, index) =>
        equalValue(item, right[index], allowRedactedRight),
      )
    );
  }
  const leftRecord = left as Record<string, unknown>;
  const rightRecord = right as Record<string, unknown>;
  const leftKeys = Object.keys(leftRecord);
  if (leftKeys.length !== Object.keys(rightRecord).length) return false;
  return leftKeys.every(
    (key) =>
      key in rightRecord &&
      equalValue(leftRecord[key], rightRecord[key], allowRedactedRight),
  );
}

/** Track unsaved system-setting edits across the settings sections. */
export function useSettingsDraft(fieldKeys: Ref<string[]>) {
  const draft = ref<Record<string, unknown>>({});
  const saved = shallowRef<Record<string, unknown>>({});
  const restartRequired = ref(false);

  const changes = (
    current: Record<string, unknown>,
    base: Record<string, unknown>,
    allowRedactedBase = false,
  ): string[] =>
    fieldKeys.value.filter((key) => {
      // Secret and recovery code rotations belong to the same control as the switch.
      const path = key === 'dashboard.totp.enable' ? 'dashboard.totp' : key;
      return !equalValue(
        getPath(current, path),
        getPath(base, path),
        allowRedactedBase,
      );
    });

  const modifiedKeys = computed(
    () => new Set(changes(draft.value, saved.value)),
  );

  function wasApplied(
    submitted: Record<string, unknown>,
    current: Record<string, unknown>,
  ): boolean {
    // `current` is a server response: its stored secrets are redacted, so only
    // the submitted-versus-observed comparison tolerates the placeholder.
    const different = new Set(changes(submitted, current, true));
    return changes(submitted, saved.value).every((key) => !different.has(key));
  }

  function discard(): void {
    draft.value = structuredClone(saved.value);
  }

  function load(config: Record<string, unknown>, needsRestart = false): void {
    markSaved(config, needsRestart);
    discard();
  }

  function snapshot(): Record<string, unknown> {
    return JSON.parse(JSON.stringify(draft.value)) as Record<string, unknown>;
  }

  function markSaved(
    submitted: Record<string, unknown>,
    needsRestart = false,
  ): void {
    // A response can arrive after the user has already made more edits.
    saved.value = submitted;
    restartRequired.value = needsRestart;
  }

  return {
    draft,
    saved,
    modifiedKeys,
    restartRequired,
    load,
    discard,
    snapshot,
    markSaved,
    wasApplied,
  };
}
