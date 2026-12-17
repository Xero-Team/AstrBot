import { defineStore } from 'pinia';
import { computed, ref } from 'vue';

export type ToastColor = 'info' | 'success' | 'error' | 'primary' | 'warning';

export interface ToastAction {
  label: string;
  onClick: () => void;
}

export interface ToastItem {
  id: number;
  message: string;
  color: ToastColor;
  timeout: number;
  closable: boolean;
  location: string;
  action: ToastAction | null;
}

export interface ToastPayload {
  message: string;
  color?: ToastColor;
  timeout?: number;
  closable?: boolean;
  location?: string;
  action?: ToastAction | null;
}

export const useToastStore = defineStore('toast', () => {
  const queue = ref<ToastItem[]>([]);
  const current = computed(() => queue.value[0] ?? null);
  let nextId = 0;

  function add({
    message,
    color = 'info',
    timeout = 3000,
    closable = true,
    location = 'top center',
    action = null,
  }: ToastPayload): void {
    queue.value.push({
      id: nextId++,
      message,
      color,
      timeout,
      closable,
      location,
      action,
    });
  }

  function shift(): void {
    queue.value.shift();
  }

  return { current, add, shift };
});
