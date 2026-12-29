import { computed, ref } from 'vue';
import { useRoute, useRouter } from 'vue-router';

type WorkspaceView = 'chat' | 'providers';

interface ChatWorkspaceOptions {
  closeSecondaryPanels: () => void;
  closeMobileSidebar: () => void;
  tm: (key: string, params?: Record<string, string | number>) => string;
}

/** Manage the chat workspace view, including the embedded provider pages. */
export function useChatWorkspace(options: ChatWorkspaceOptions) {
  const route = useRoute();
  const router = useRouter();
  const activeWorkspace = ref<WorkspaceView>('chat');

  const isProviderWorkspace = computed(
    () => activeWorkspace.value === 'providers',
  );

  const providerWorkspaceType = computed(() =>
    route.query?.type === 'speech_to_text' ||
    route.query?.type === 'text_to_speech'
      ? route.query.type
      : 'chat_completion',
  );

  const providerWorkspaceTypes = computed(() => [
    {
      value: 'chat_completion',
      label: options.tm('providerWorkspace.chatCompletion'),
      icon: 'mdi-message-text',
    },
    {
      value: 'speech_to_text',
      label: options.tm('providerWorkspace.speechToText'),
      icon: 'mdi-microphone-message',
    },
    {
      value: 'text_to_speech',
      label: options.tm('providerWorkspace.textToSpeech'),
      icon: 'mdi-volume-high',
    },
  ]);

  const selectedProviderWorkspaceType = computed(
    () =>
      providerWorkspaceTypes.value.find(
        (type) => type.value === providerWorkspaceType.value,
      ) ?? providerWorkspaceTypes.value[0],
  );

  function showChatWorkspace() {
    activeWorkspace.value = 'chat';
  }

  async function openProviderWorkspace(type = 'chat_completion') {
    options.closeSecondaryPanels();
    activeWorkspace.value = 'providers';
    await router.push({ path: '/chat/models', query: { type } });
    options.closeMobileSidebar();
  }

  async function backToNavigation() {
    const previousRoute =
      sessionStorage.getItem('astrbot:last_bot_route') || '/';
    await router.push(previousRoute.startsWith('/chat') ? '/' : previousRoute);
    options.closeMobileSidebar();
  }

  return {
    activeWorkspace,
    isProviderWorkspace,
    providerWorkspaceType,
    providerWorkspaceTypes,
    selectedProviderWorkspaceType,
    showChatWorkspace,
    openProviderWorkspace,
    backToNavigation,
  };
}
