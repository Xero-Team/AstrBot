<template>
  <div class="settings-tab">
    <v-card variant="outlined">
      <v-card-title class="pa-4">{{ t('settings.title') }}</v-card-title>

      <v-card-text class="pa-6">
        <v-form ref="formRef">
          <!-- 基本设置 -->
          <h3 class="text-title-small mb-4">{{ t('settings.basic') }}</h3>

          <v-row>
            <v-col cols="12" md="6">
              <v-text-field
                v-model.number="formData.chunk_size"
                :label="t('settings.chunkSize')"
                type="number"
                variant="outlined"
                density="comfortable"
              />
            </v-col>
            <v-col cols="12" md="6">
              <v-text-field
                v-model.number="formData.chunk_overlap"
                :label="t('settings.chunkOverlap')"
                type="number"
                variant="outlined"
                density="comfortable"
              />
            </v-col>
          </v-row>

          <!-- 检索设置 -->
          <h3 class="text-title-small mb-4 mt-6">
            {{ t('settings.retrieval') }}
          </h3>

          <v-row>
            <v-col cols="12" md="6">
              <v-text-field
                v-model.number="formData.top_k_dense"
                :label="t('settings.topKDense')"
                type="number"
                variant="outlined"
                density="comfortable"
              />
            </v-col>
            <v-col cols="12" md="6">
              <v-text-field
                v-model.number="formData.top_k_sparse"
                :label="t('settings.topKSparse')"
                type="number"
                variant="outlined"
                density="comfortable"
              />
            </v-col>
            <!-- <v-col cols="12" md="4">
              <v-text-field
                v-model.number="formData.top_m_final"
                :label="t('settings.topMFinal')"
                type="number"
                variant="outlined"
                density="comfortable"
              />
            </v-col> -->
          </v-row>

          <!-- 模型设置 -->
          <h3 class="text-title-small mb-4 mt-6">
            {{ t('settings.embeddingProvider') }}
          </h3>

          <v-row>
            <v-col cols="12" md="6">
              <v-select
                v-model="formData.embedding_provider_id"
                :items="embeddingProviders"
                :item-title="(item) => item.embedding_model || item.id"
                :item-value="'id'"
                :label="t('settings.embeddingProvider')"
                variant="outlined"
                density="comfortable"
                :disabled="true"
                @update:model-value="handleEmbeddingProviderChange"
              />
            </v-col>
            <v-col cols="12" md="6">
              <v-select
                v-model="formData.rerank_provider_id"
                :items="rerankProviders"
                :item-title="(item) => item.rerank_model || item.id"
                :item-value="'id'"
                :label="t('settings.rerankProvider')"
                variant="outlined"
                density="comfortable"
                clearable
              />
            </v-col>
          </v-row>

          <v-alert type="info" variant="tonal" class="mt-4">
            {{ t('settings.tips') }}
          </v-alert>

          <v-alert
            v-if="showEmbeddingWarning"
            type="warning"
            variant="tonal"
            class="mt-4"
          >
            <strong>注意:</strong>
            修改嵌入模型会导致现有的向量数据失效,建议重新上传文档。不同的嵌入模型生成的向量不兼容,可能导致检索结果不准确。
          </v-alert>
        </v-form>
      </v-card-text>

      <v-card-actions class="pa-4">
        <v-spacer />
        <v-btn
          color="primary"
          variant="elevated"
          prepend-icon="mdi-content-save"
          :loading="saving"
          @click="saveSettings"
        >
          {{ t('settings.save') }}
        </v-btn>
      </v-card-actions>
    </v-card>

    <!-- Embedding Provider修改确认对话框 -->
    <v-dialog
      v-model="embeddingChangeDialog"
      max-width="500px"
      persistent
      :aria-label="t('settings.embeddingChangeTitle')"
    >
      <v-card>
        <v-card-title class="bg-warning text-white">
          <v-icon class="mr-2">mdi-alert</v-icon>
          确认修改嵌入模型
        </v-card-title>
        <v-card-text class="pa-6">
          <v-alert type="warning" variant="tonal" class="mb-4">
            <strong>警告:</strong> 修改嵌入模型将导致以下影响:
          </v-alert>
          <ul class="text-body-2">
            <li>现有的向量数据将失效</li>
            <li>检索功能可能无法正常工作</li>
            <li>建议删除现有文档后重新上传</li>
            <li>不同嵌入模型生成的向量不兼容</li>
          </ul>
          <div class="mt-4 text-body-2">
            您确定要将嵌入模型从
            <strong>{{ originalEmbeddingProvider }}</strong> 修改为
            <strong>{{ pendingEmbeddingProvider }}</strong> 吗?
          </div>
        </v-card-text>
        <v-card-actions class="pa-4">
          <v-spacer />
          <v-btn variant="text" @click="cancelEmbeddingChange"> 取消 </v-btn>
          <v-btn
            color="warning"
            variant="elevated"
            @click="confirmEmbeddingChange"
          >
            确认修改
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, watch, onMounted } from 'vue';
import { knowledgeApi, providerApi, type OpenConfig } from '@/api/v1';
import { useModuleI18n } from '@/i18n/composables';
import { useToast } from '@/utils/toast';
import type { ToastColor } from '@/stores/toast';

interface KnowledgeBaseSettings {
  kb_id?: string;
  chunk_size?: number;
  chunk_overlap?: number;
  top_k_dense?: number;
  top_k_sparse?: number;
  embedding_provider_id?: string | null;
  rerank_provider_id?: string | null;
}

interface ProviderItem {
  id: string;
  provider_type: 'embedding' | 'rerank' | string;
  embedding_model?: string | null;
  rerank_model?: string | null;
}

function asProviderItems(data: unknown): ProviderItem[] {
  return Array.isArray(data) ? data : [];
}

const { tm: t } = useModuleI18n('features/knowledge-base/detail');

const props = defineProps<{
  kb: KnowledgeBaseSettings;
}>();

const emit = defineEmits<{
  (event: 'updated', saved: OpenConfig): void;
}>();

// 状态
const saving = ref(false);
const formRef = ref();
const embeddingProviders = ref<ProviderItem[]>([]);
const rerankProviders = ref<ProviderItem[]>([]);
const originalEmbeddingProvider = ref('');
const showEmbeddingWarning = ref(false);
const embeddingChangeDialog = ref(false);
const pendingEmbeddingProvider = ref('');

const { toast } = useToast();

const showSnackbar = (text: string, color: ToastColor = 'success') => {
  toast(text, color);
};

// 表单数据
const formData = ref({
  chunk_size: 512,
  chunk_overlap: 50,
  top_k_dense: 50,
  top_k_sparse: 50,
  embedding_provider_id: '',
  rerank_provider_id: '',
});

// 监听 kb 变化,更新表单
watch(
  () => props.kb,
  (kb) => {
    if (kb) {
      formData.value = {
        chunk_size: kb.chunk_size || 512,
        chunk_overlap: kb.chunk_overlap || 50,
        top_k_dense: kb.top_k_dense || 50,
        top_k_sparse: kb.top_k_sparse || 50,
        // top_m_final: kb.top_m_final || 5,
        embedding_provider_id: kb.embedding_provider_id || '',
        rerank_provider_id: kb.rerank_provider_id || '',
      };
      // 保存原始的embedding provider
      originalEmbeddingProvider.value = kb.embedding_provider_id || '';
    }
  },
  { immediate: true },
);

// 加载提供商列表
const loadProviders = async () => {
  try {
    const response = await providerApi.listByProviderType('embedding,rerank');
    if (response.data.status === 'ok') {
      const providers = asProviderItems(response.data.data);
      embeddingProviders.value = providers.filter(
        (p) => p.provider_type === 'embedding',
      );
      rerankProviders.value = providers.filter(
        (p) => p.provider_type === 'rerank',
      );
    }
  } catch (error) {
    console.error('Failed to load providers:', error);
  }
};

// 处理embedding provider变更
const handleEmbeddingProviderChange = (newValue: string) => {
  if (newValue && newValue !== originalEmbeddingProvider.value) {
    // 显示警告并需要确认
    showEmbeddingWarning.value = true;
    pendingEmbeddingProvider.value = newValue;
    embeddingChangeDialog.value = true;
  } else {
    showEmbeddingWarning.value = false;
  }
};

// 确认修改embedding provider
const confirmEmbeddingChange = () => {
  formData.value.embedding_provider_id = pendingEmbeddingProvider.value;
  embeddingChangeDialog.value = false;
  showEmbeddingWarning.value = true;
};

// 取消修改embedding provider
const cancelEmbeddingChange = () => {
  formData.value.embedding_provider_id = originalEmbeddingProvider.value;
  embeddingChangeDialog.value = false;
  showEmbeddingWarning.value = false;
  pendingEmbeddingProvider.value = '';
};

// 保存设置
const saveSettings = async () => {
  if (!props.kb.kb_id) return;
  const { valid } = await formRef.value.validate();
  if (!valid) return;

  saving.value = true;
  try {
    const response = await knowledgeApi.update(props.kb.kb_id, {
      chunk_size: formData.value.chunk_size,
      chunk_overlap: formData.value.chunk_overlap,
      top_k_dense: formData.value.top_k_dense,
      top_k_sparse: formData.value.top_k_sparse,
      // top_m_final: formData.value.top_m_final,
      rerank_provider_id: formData.value.rerank_provider_id,
    });

    if (response.data.status === 'ok') {
      showSnackbar(t('settings.saveSuccess'));
      emit('updated', response.data.data);
    } else {
      showSnackbar(response.data.message || t('settings.saveFailed'), 'error');
    }
  } catch (error) {
    console.error('Failed to save settings:', error);
    showSnackbar(t('settings.saveFailed'), 'error');
  } finally {
    saving.value = false;
  }
};

onMounted(() => {
  void loadProviders();
});
</script>

<style scoped>
.settings-tab {
  animation: fadeIn 0.3s ease;
}

@keyframes fadeIn {
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
}
</style>
