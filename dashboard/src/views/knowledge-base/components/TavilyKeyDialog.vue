<template>
  <v-dialog
    v-model="dialog"
    max-width="500px"
    persistent
    :aria-label="t('tavily.title')"
  >
    <v-card>
      <v-card-title class="text-title-medium">
        配置 Tavily API Key
      </v-card-title>
      <v-card-text>
        <p class="mb-4 text-body-2 text-medium-emphasis">
          为了使用基于网页的知识库功能，需要提供 Tavily API Key。您可以从
          <a href="https://tavily.com/" target="_blank">Tavily 官网</a> 获取。
        </p>
        <v-text-field
          v-model="apiKey"
          label="Tavily API Key"
          variant="outlined"
          :loading="saving"
          :error-messages="errorMessage"
          autofocus
          clearable
          placeholder="tvly-..."
        />
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" :disabled="saving" @click="closeDialog">
          取消
        </v-btn>
        <v-btn
          color="primary"
          variant="elevated"
          :loading="saving"
          @click="saveKey"
        >
          保存
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>

  <DashboardStepUpDialog
    v-model="stepUpDialogOpen"
    :loading="stepUpLoading"
    :error-message="stepUpErrorMessage"
    @confirm="submitStepUp"
    @cancel="cancelStepUp"
  />
</template>

<script setup lang="ts">
import { ref, watch } from 'vue';
import DashboardStepUpDialog from '@/components/shared/DashboardStepUpDialog.vue';
import { useDashboardStepUp } from '@/composables/useDashboardStepUp';
import { useDefaultProfileUpdate } from '@/composables/useConfigProfileSave';
import { resolveErrorMessage } from '@/utils/errorUtils';
import { useModuleI18n } from '@/i18n/composables';

interface ProviderSettings {
  websearch_tavily_key?: string[];
  websearch_route?: string[];
  [key: string]: unknown;
}

interface DashboardConfig {
  provider_settings?: ProviderSettings;
  [key: string]: unknown;
}

const props = defineProps<{
  modelValue: boolean;
}>();

const emit = defineEmits(['update:modelValue', 'success']);

const { tm: t } = useModuleI18n('features/knowledge-base/detail');

const dialog = ref(props.modelValue);
const apiKey = ref('');
const saving = ref(false);
const errorMessage = ref('');
const {
  dialogOpen: stepUpDialogOpen,
  loading: stepUpLoading,
  errorMessage: stepUpErrorMessage,
  requestStepUp,
  submitStepUp,
  cancelStepUp,
} = useDashboardStepUp();
const defaultProfile = useDefaultProfileUpdate<DashboardConfig>(requestStepUp);

watch(
  () => props.modelValue,
  (val) => {
    dialog.value = val;
    if (val) {
      // Reset state when dialog opens
      apiKey.value = '';
      errorMessage.value = '';
      saving.value = false;
    }
  },
);

const closeDialog = () => {
  emit('update:modelValue', false);
};

const saveKey = async () => {
  if (!apiKey.value.trim()) {
    errorMessage.value = 'API Key 不能为空';
    return;
  }
  errorMessage.value = '';
  saving.value = true;
  try {
    // 1. 获取当前配置
    const { config: currentConfig, revision } = await defaultProfile.read();

    // 2. 更新配置
    if (!currentConfig.provider_settings) {
      currentConfig.provider_settings = {};
    }
    currentConfig.provider_settings.websearch_tavily_key = [
      apiKey.value.trim(),
    ];
    // 同时确保 tavily 在搜索来源路由中
    const route = currentConfig.provider_settings.websearch_route;
    const routeList = Array.isArray(route) ? route : [];
    if (!routeList.includes('tavily')) {
      currentConfig.provider_settings.websearch_route = [
        ...routeList,
        'tavily',
      ];
    }

    // 3. 保存整个配置
    const saveResponse = await defaultProfile.update(currentConfig, revision);
    if (!saveResponse) return;

    if (saveResponse.data.status === 'ok') {
      emit('success');
      closeDialog();
    } else {
      errorMessage.value =
        saveResponse.data.message || '保存失败，请检查 Key 是否正确';
    }
  } catch (error) {
    errorMessage.value = resolveErrorMessage(error, '保存失败，发生未知错误');
  } finally {
    saving.value = false;
  }
};
</script>
