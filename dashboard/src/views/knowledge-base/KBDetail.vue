<template>
  <div class="kb-detail-page">
    <!-- 加载状态 -->
    <KnowledgeBaseLoadState
      :loading="loading"
      :load-error="loadError"
      :t="t"
      @retry="loadKB"
    />

    <!-- 主内容 -->
    <div v-if="!loading && !loadError" class="kb-content">
      <!-- 标签页 -->
      <v-tabs v-model="activeTab" class="mb-6" color="primary">
        <v-tab value="overview">
          <v-icon start>mdi-information-outline</v-icon>
          {{ t('tabs.overview') }}
        </v-tab>
        <v-tab value="documents">
          <v-icon start>mdi-file-document-multiple</v-icon>
          {{ t('tabs.documents') }}
          <v-chip class="ml-2" size="small" variant="tonal">{{
            kb.doc_count || 0
          }}</v-chip>
        </v-tab>
        <v-tab value="retrieval">
          <v-icon start>mdi-magnify</v-icon>
          {{ t('tabs.retrieval') }}
        </v-tab>
        <v-tab value="settings">
          <v-icon start>mdi-cog</v-icon>
          {{ t('tabs.settings') }}
        </v-tab>
      </v-tabs>

      <!-- 标签页内容 -->
      <v-window v-model="activeTab" class="kb-detail-page__tabs-content">
        <!-- 概览 -->
        <v-window-item value="overview">
          <v-row>
            <v-col cols="12" md="6">
              <v-card variant="outlined">
                <v-card-title>{{ t('overview.title') }}</v-card-title>
                <v-card-text>
                  <v-list density="comfortable">
                    <v-list-item>
                      <template #prepend>
                        <v-icon>mdi-label</v-icon>
                      </template>
                      <v-list-item-title>{{
                        t('overview.name')
                      }}</v-list-item-title>
                      <v-list-item-subtitle>{{
                        kb.kb_name
                      }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item v-if="kb.description">
                      <template #prepend>
                        <v-icon>mdi-text</v-icon>
                      </template>
                      <v-list-item-title>{{
                        t('overview.description')
                      }}</v-list-item-title>
                      <v-list-item-subtitle>{{
                        kb.description
                      }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item>
                      <template #prepend>
                        <v-icon>mdi-emoticon</v-icon>
                      </template>
                      <v-list-item-title>{{
                        t('overview.emoji')
                      }}</v-list-item-title>
                      <v-list-item-subtitle>{{
                        kb.emoji || '📚'
                      }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item>
                      <template #prepend>
                        <v-icon>mdi-calendar-plus</v-icon>
                      </template>
                      <v-list-item-title>{{
                        t('overview.createdAt')
                      }}</v-list-item-title>
                      <v-list-item-subtitle>{{
                        formatDate(kb.created_at)
                      }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item>
                      <template #prepend>
                        <v-icon>mdi-calendar-edit</v-icon>
                      </template>
                      <v-list-item-title>{{
                        t('overview.updatedAt')
                      }}</v-list-item-title>
                      <v-list-item-subtitle>{{
                        formatDate(kb.updated_at)
                      }}</v-list-item-subtitle>
                    </v-list-item>
                  </v-list>
                </v-card-text>
              </v-card>
            </v-col>

            <v-col cols="12" md="6">
              <v-card variant="outlined" class="mb-4">
                <v-card-title>{{ t('overview.stats') }}</v-card-title>
                <v-card-text>
                  <v-row>
                    <v-col cols="6">
                      <div class="stat-box">
                        <v-icon size="48" color="primary"
                          >mdi-file-document</v-icon
                        >
                        <div class="stat-value">{{ kb.doc_count || 0 }}</div>
                        <div class="stat-label">
                          {{ t('overview.docCount') }}
                        </div>
                      </div>
                    </v-col>
                    <v-col cols="6">
                      <div class="stat-box">
                        <v-icon size="48" color="secondary"
                          >mdi-text-box</v-icon
                        >
                        <div class="stat-value">{{ kb.chunk_count || 0 }}</div>
                        <div class="stat-label">
                          {{ t('overview.chunkCount') }}
                        </div>
                      </div>
                    </v-col>
                  </v-row>
                </v-card-text>
              </v-card>

              <v-card variant="outlined">
                <v-card-title>{{ t('overview.embeddingModel') }}</v-card-title>
                <v-card-text>
                  <v-list density="comfortable">
                    <v-list-item>
                      <template #prepend>
                        <v-icon>mdi-vector-point</v-icon>
                      </template>
                      <v-list-item-title>{{
                        t('overview.embeddingModel')
                      }}</v-list-item-title>
                      <v-list-item-subtitle>{{
                        kb.embedding_provider_id || t('overview.notSet')
                      }}</v-list-item-subtitle>
                    </v-list-item>

                    <v-list-item>
                      <template #prepend>
                        <v-icon>mdi-sort-ascending</v-icon>
                      </template>
                      <v-list-item-title>{{
                        t('overview.rerankModel')
                      }}</v-list-item-title>
                      <v-list-item-subtitle>{{
                        kb.rerank_provider_id || t('overview.notSet')
                      }}</v-list-item-subtitle>
                    </v-list-item>
                  </v-list>
                </v-card-text>
              </v-card>
            </v-col>
          </v-row>
        </v-window-item>

        <!-- 文档管理 -->
        <v-window-item value="documents">
          <DocumentsTab :kb-id="kbId" :kb="kb" @refresh="loadKB('stats')" />
        </v-window-item>

        <!-- 知识库检索 -->
        <v-window-item value="retrieval">
          <RetrievalTab :kb-id="kbId" />
        </v-window-item>

        <!-- 设置 -->
        <v-window-item value="settings">
          <SettingsTab :kb="kb" @updated="onSettingsUpdated" />
        </v-window-item>
      </v-window>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, watch } from 'vue';
import { useRoute } from 'vue-router';
import { knowledgeApi, type OpenConfig } from '@/api/v1';
import { useModuleI18n } from '@/i18n/composables';
import { useToast } from '@/utils/toast';
import type { ToastColor } from '@/stores/toast';
import DocumentsTab from './components/DocumentsTab.vue';
import KnowledgeBaseLoadState from './components/KnowledgeBaseLoadState.vue';
import RetrievalTab from './components/RetrievalTab.vue';
import SettingsTab from './components/SettingsTab.vue';

interface KnowledgeBaseDetail {
  kb_id?: string;
  kb_name?: string;
  description?: string | null;
  emoji?: string | null;
  created_at?: string;
  updated_at?: string;
  doc_count?: number;
  chunk_count?: number;
  embedding_provider_id?: string | null;
  rerank_provider_id?: string | null;
}

const { tm: t } = useModuleI18n('features/knowledge-base/detail');
const route = useRoute();

const emit = defineEmits<{
  (event: 'title-change', title: string): void;
}>();

const kbId = ref(route.params.kbId as string);
const loading = ref(true);
const loadError = ref(false);
const activeTab = ref('overview');
const kb = ref<KnowledgeBaseDetail>({});

const { toast } = useToast();

const showSnackbar = (text: string, color: ToastColor = 'success') => {
  toast(text, color);
};

let kbRequestId = 0;

// 加载知识库详情
const loadKB = async (mode: 'initial' | 'stats' = 'initial') => {
  const background = mode !== 'initial';
  if (background && loading.value) return;
  const requestId = ++kbRequestId;
  if (!background) {
    loading.value = true;
    loadError.value = false;
  }
  try {
    const response = await knowledgeApi.get(kbId.value);
    if (requestId !== kbRequestId) return;
    if (response.data.status === 'ok') {
      const data = response.data.data;
      if (mode === 'stats' && kb.value && typeof kb.value === 'object') {
        // 就地更新计数，避免 SettingsTab 重置未保存的编辑内容
        kb.value.doc_count = data.doc_count;
        kb.value.chunk_count = data.chunk_count;
        kb.value.updated_at = data.updated_at;
      } else {
        kb.value = data;
        loadError.value = false;
        emit('title-change', kb.value.kb_name || '');
      }
    } else {
      if (!background) loadError.value = true;
      showSnackbar(response.data.message || t('states.loadError'), 'error');
    }
  } catch (error) {
    if (requestId !== kbRequestId) return;
    console.error('Failed to load knowledge base:', error);
    if (!background) loadError.value = true;
    showSnackbar(t('states.loadError'), 'error');
  } finally {
    if (!background && requestId === kbRequestId) {
      loading.value = false;
    }
  }
};

const onSettingsUpdated = (saved: OpenConfig) => {
  // 并发上传可能覆盖刷新结果，这里先应用已保存的设置
  kb.value = saved;
  void loadKB('stats');
};

// 格式化日期
const formatDate = (dateStr?: string) => {
  if (!dateStr) return '-';
  const date = new Date(dateStr);
  return date.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
};

onMounted(() => {
  void loadKB();
});

onUnmounted(() => {
  kbRequestId += 1;
});

watch(
  () => kb.value?.kb_name,
  (name) => {
    emit('title-change', name || '');
  },
);
</script>

<style scoped>
.kb-detail-page {
  width: 100%;
}

.stat-box {
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: var(--astrbot-space-6);
  text-align: center;
  border-radius: 8px;
  background: rgb(var(--v-theme-surface-variant));
}

.stat-box:hover {
  background: rgb(var(--v-theme-surface-variant));
}

.stat-value {
  font-size: 24px;
  line-height: 32px;
  font-weight: 600;
  margin-top: 8px;
}

.stat-label {
  font-size: 14px;
  line-height: 20px;
  margin-top: 4px;
}

.kb-detail-page__tabs-content {
  padding: var(--astrbot-space-2);
}

/* 响应式设计 */
@media (max-width: 768px) {
  .kb-title {
    font-size: 1.25rem;
  }
}
</style>
