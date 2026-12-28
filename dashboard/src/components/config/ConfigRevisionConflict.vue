<script setup lang="ts">
import { useModuleI18n } from '@/i18n/composables';
import { askForConfirmation, useConfirmDialog } from '@/utils/confirmDialog';

const emit = defineEmits<{ reload: [] }>();
const { tm } = useModuleI18n('features/config');
const confirmDialog = useConfirmDialog();

async function reload() {
  if (await askForConfirmation(tm('profileConflict.confirm'), confirmDialog)) {
    emit('reload');
  }
}
</script>

<template>
  <v-alert type="warning" density="compact" variant="tonal" class="mb-4">
    {{ tm('profileConflict.message') }}
    <v-btn size="small" variant="text" @click="reload">
      {{ tm('profileConflict.reload') }}
    </v-btn>
  </v-alert>
</template>
