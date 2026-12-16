<script setup lang="ts">
import { ref, watch, computed } from 'vue';
import { useDisplay, useTheme } from 'vuetify';
import { changelogApi, statsApi } from '@/api/v1';
import { useI18n } from '@/i18n/composables';
import { scrollToAnchorWithin } from '@/utils/anchorScroll';
import { MarkdownRender, enableKatex, enableMermaid } from 'markstream-vue';
import 'markstream-vue/index.css';
import 'katex/dist/katex.min.css';

enableKatex();
enableMermaid();

const { t } = useI18n();
const { smAndDown, xs } = useDisplay();
const theme = useTheme();

const props = defineProps({
  modelValue: {
    type: Boolean,
    default: false,
  },
});

const emit = defineEmits(['update:modelValue']);

const dialog = computed({
  get: () => props.modelValue,
  set: (value) => {
    emit('update:modelValue', value);
  },
});

const changelogContent = ref('');
const changelogLoading = ref(false);
const changelogError = ref('');
const changelogVersion = ref('');
const selectedVersion = ref('');
const availableVersions = ref<string[]>([]);
const loadingVersions = ref(false);
const scrollContainer = ref<HTMLElement | null>(null);

// 获取当前版本号（从版本信息中提取）
async function getCurrentVersion() {
  try {
    const res = await statsApi.version();
    const version = res.data.data?.version || '';
    changelogVersion.value = version;
    selectedVersion.value = version;
    return version;
  } catch (err) {
    console.error('Failed to get version:', err);
    return '';
  }
}

// 加载更新日志
async function loadChangelog(version?: string) {
  const targetVersion =
    version || selectedVersion.value || changelogVersion.value;
  if (!targetVersion) {
    changelogError.value = t('core.navigation.changelogDialog.selectVersion');
    return;
  }

  changelogLoading.value = true;
  changelogError.value = '';
  changelogContent.value = '';

  try {
    const res = await changelogApi.get(targetVersion);

    if (res.data.status === 'ok') {
      changelogContent.value = res.data.data.content as string;
      selectedVersion.value = targetVersion;
    } else {
      changelogError.value =
        res.data.message || t('core.navigation.changelogDialog.error');
    }
  } catch (err) {
    console.error('Failed to load changelog:', err);
    const error = err as {
      response?: { status?: number; data?: { message?: string } };
    };
    if (
      error.response?.status === 404 ||
      error.response?.data?.message?.includes('not found')
    ) {
      changelogError.value = t('core.navigation.changelogDialog.notFound');
    } else {
      changelogError.value = t('core.navigation.changelogDialog.error');
    }
  } finally {
    changelogLoading.value = false;
  }
}

// 获取所有可用版本列表
async function loadAvailableVersions() {
  loadingVersions.value = true;
  try {
    const res = await changelogApi.listVersions();
    if (res.data.status === 'ok') {
      availableVersions.value = res.data.data.versions || [];
    }
  } catch (err) {
    console.error('Failed to load versions:', err);
  } finally {
    loadingVersions.value = false;
  }
}

// 版本选择变化时加载对应的更新日志
function onVersionChange() {
  if (selectedVersion.value) {
    void loadChangelog(selectedVersion.value);
  }
}

function handleChangelogClick(event: MouseEvent) {
  scrollToAnchorWithin(event, scrollContainer.value);
}

// 监听对话框打开，初始化数据
watch(dialog, async (newValue) => {
  if (newValue) {
    // 加载版本列表
    await loadAvailableVersions();

    // 获取当前版本
    if (!changelogVersion.value) {
      await getCurrentVersion();
    }

    // 如果当前版本在列表中，默认选择当前版本
    if (
      changelogVersion.value &&
      availableVersions.value.includes(changelogVersion.value)
    ) {
      selectedVersion.value = changelogVersion.value;
      await loadChangelog();
    } else if (availableVersions.value.length > 0) {
      // 否则选择第一个（最新的）
      selectedVersion.value = availableVersions.value[0];
      await loadChangelog(availableVersions.value[0]);
    }
  } else {
    // 关闭时重置状态
    changelogContent.value = '';
    changelogError.value = '';
  }
});

// 初始化时获取版本号
void getCurrentVersion();
</script>

<template>
  <v-dialog
    :model-value="dialog"
    :width="smAndDown ? '100%' : '800'"
    :fullscreen="xs"
    max-width="1000"
    scrollable
    :aria-label="t('core.navigation.changelogDialog.title')"
    @update:model-value="dialog = $event"
  >
    <v-card class="changelog-dialog">
      <v-card-title class="d-flex justify-space-between align-center">
        <span class="text-headline-small">{{
          t('core.navigation.changelogDialog.title')
        }}</span>
        <v-btn
          icon
          flat
          :aria-label="t('core.common.close')"
          @click="dialog = false"
        >
          <v-icon>mdi-close</v-icon>
        </v-btn>
      </v-card-title>
      <v-card-text class="changelog-dialog__content pb-5">
        <!-- 版本选择器 -->
        <div class="mb-4">
          <v-select
            v-model="selectedVersion"
            :items="availableVersions"
            :label="t('core.navigation.changelogDialog.selectVersion')"
            :loading="loadingVersions"
            variant="outlined"
            density="compact"
            @update:model-value="onVersionChange"
          >
            <template #item="{ internalItem, props: itemProps }">
              <v-list-item v-bind="itemProps" :title="`v${internalItem.value}`">
                <template
                  v-if="internalItem.value === changelogVersion"
                  #append
                >
                  <v-chip size="x-small" color="primary" variant="tonal">
                    {{ t('core.navigation.changelogDialog.current') }}
                  </v-chip>
                </template>
              </v-list-item>
            </template>
            <template #selection="{ internalItem }">
              <span>v{{ internalItem.value }}</span>
            </template>
          </v-select>
        </div>

        <!-- 更新日志内容 -->
        <div
          ref="scrollContainer"
          class="changelog-dialog__scroll"
          @click="handleChangelogClick"
        >
          <div v-if="changelogLoading" class="text-center py-8">
            <v-progress-circular
              indeterminate
              color="primary"
            ></v-progress-circular>
            <div class="mt-4">
              {{ t('core.navigation.changelogDialog.loading') }}
            </div>
          </div>
          <v-alert
            v-else-if="changelogError"
            type="error"
            variant="tonal"
            border="start"
          >
            {{ changelogError }}
          </v-alert>
          <div v-else-if="changelogContent" class="changelog-content">
            <MarkdownRender
              :content="changelogContent"
              :is-dark="theme.global.current.value.dark"
              :typewriter="false"
              class="markdown-content"
            />
          </div>
        </div>
      </v-card-text>
      <v-card-actions class="changelog-dialog__actions">
        <v-spacer></v-spacer>
        <v-btn color="primary" variant="text" @click="dialog = false">
          {{ t('core.common.close') }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style>
.changelog-dialog {
  display: flex;
  flex-direction: column;
  max-height: min(86dvh, 900px);
  overflow: hidden;
}

.changelog-dialog__content {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  min-height: 0;
  overflow: hidden;
}

.changelog-dialog__scroll {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}

.changelog-dialog__actions {
  flex: 0 0 auto;
}

.changelog-content {
  padding: 8px 0;
}
</style>
