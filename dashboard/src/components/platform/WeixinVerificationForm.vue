<template>
  <form class="mt-3" @submit.prevent="submit">
    <v-text-field
      v-model="code"
      :label="tm('registrationAction.weixinOc.codeLabel')"
      :error-messages="
        rejected ? tm('registrationAction.weixinOc.codeRejected') : []
      "
      inputmode="numeric"
      autocomplete="one-time-code"
      density="compact"
      variant="outlined"
    />
    <v-btn type="submit" color="primary" :disabled="!valid">
      {{ tm('registrationAction.weixinOc.submitCode') }}
    </v-btn>
  </form>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue';
import { useModuleI18n } from '@/i18n/composables';

defineProps<{ rejected?: boolean }>();
const emit = defineEmits<{ (event: 'submit', code: string): void }>();
const { tm } = useModuleI18n('features/platform');
const code = ref('');
const valid = computed(() => /^\d+$/.test(code.value.trim()));

function submit(): void {
  if (!valid.value) return;
  emit('submit', code.value.trim());
  code.value = '';
}
</script>
