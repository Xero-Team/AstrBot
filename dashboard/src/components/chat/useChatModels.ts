import { ref, watch, type Ref } from 'vue';
import { chatApi } from '@/api/v1';
import {
  readStoredValue,
  removeStoredValue,
  writeStoredValue,
} from '@/components/chat/chatHelpers';
import type { MultiModelSelection } from '@/components/chat/MultiModelMenu.vue';
import { useProviderModelSelection } from '@/composables/useProviderModelSelection';

export interface ChatProviderSelection {
  providerId: string;
  modelName: string;
}

interface ChatModelsOptions {
  currentSessionId: Ref<string>;
  selectedTokenProviderId: Ref<string>;
  getInputSelection: () => ChatProviderSelection | null;
}

const SESSION_PROVIDER_STORAGE_PREFIX = 'chat.sessionProvider.';

/** Manage provider/model selection persistence and multi-model chat features. */
export function useChatModels(options: ChatModelsOptions) {
  const {
    selectedProviderId: currentProviderId,
    selectedModelName: currentModelName,
    setSelection: setProviderSelection,
  } = useProviderModelSelection();

  const multiModelEnabled = ref(false);
  const multiModelMax = ref(3);
  const multiModelSelection = ref<MultiModelSelection[]>([]);

  /** Read a validated provider/model choice for one chat session. */
  function readSessionProviderSelection(sessionId: string) {
    try {
      const raw = readStoredValue(SESSION_PROVIDER_STORAGE_PREFIX + sessionId);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (
        parsed &&
        typeof parsed.providerId === 'string' &&
        parsed.providerId
      ) {
        return {
          providerId: parsed.providerId,
          modelName:
            typeof parsed.modelName === 'string' ? parsed.modelName : '',
        };
      }
    } catch {
      // Ignore corrupted entries.
    }
    return null;
  }

  /** Persist a provider/model choice without blocking chat interactions. */
  function writeSessionProviderSelection(
    sessionId: string,
    selection: { providerId?: string; modelName?: string } | null,
  ) {
    if (!sessionId) return;
    if (!selection?.providerId) {
      removeStoredValue(SESSION_PROVIDER_STORAGE_PREFIX + sessionId);
      return;
    }
    writeStoredValue(
      SESSION_PROVIDER_STORAGE_PREFIX + sessionId,
      JSON.stringify({
        providerId: selection.providerId,
        modelName: selection.modelName || '',
      }),
    );
  }

  function restoreSessionProviderSelection(sessionId: string) {
    const storedSelection = readSessionProviderSelection(sessionId);
    setProviderSelection(
      storedSelection?.providerId || '',
      storedSelection?.modelName || '',
    );
  }

  function getSelectedProviderSelection(): ChatProviderSelection {
    const inputSelection = options.getInputSelection();
    if (
      currentProviderId.value &&
      inputSelection?.providerId === currentProviderId.value
    ) {
      options.selectedTokenProviderId.value = inputSelection.providerId;
      return inputSelection;
    }
    options.selectedTokenProviderId.value = currentProviderId.value;
    return {
      providerId: currentProviderId.value,
      modelName: currentModelName.value,
    };
  }

  // Remember the model picked by the user for the active session.
  watch([currentProviderId, currentModelName], ([providerId, modelName]) => {
    writeSessionProviderSelection(options.currentSessionId.value, {
      providerId,
      modelName,
    });
  });

  async function loadChatFeatures() {
    try {
      const response = await chatApi.getFeatures();
      const data = response.data.data;
      multiModelEnabled.value = Boolean(data?.multi_model?.enable);
      multiModelMax.value = data?.multi_model?.max_models || 3;
      if (!multiModelEnabled.value) {
        multiModelSelection.value = [];
      }
    } catch (error) {
      console.error('Failed to load chat features:', error);
    }
  }

  return {
    getSelectedProviderSelection,
    restoreSessionProviderSelection,
    writeSessionProviderSelection,
    multiModelEnabled,
    multiModelMax,
    multiModelSelection,
    loadChatFeatures,
  };
}
