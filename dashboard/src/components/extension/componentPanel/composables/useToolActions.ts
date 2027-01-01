/**
 * Tool actions composable
 */
import { ref, computed, type Ref } from 'vue';
import { toolApi } from '@/api/v1';
import type { ToastColor } from '@/stores/toast';
import { resolveErrorMessage } from '@/utils/errorUtils';
import { normalizeTextInput } from '@/utils/inputValue';
import type { ToolItem } from '@/domain/tools';
import type { ToolSummary } from '../types';

export function useToolActions(
  tools: Ref<ToolItem[]>,
  toast: (message: string, color?: ToastColor) => void,
) {
  const toolSearch = ref('');
  const showBuiltinTools = ref(true);
  const deletingSavedTools = ref<Set<string>>(new Set());
  const pendingToolActions = new Set<string>();
  let parallelExecutionPending = false;

  const filteredTools = computed(() => {
    let result = tools.value;

    // Filter builtin tools
    if (!showBuiltinTools.value) {
      result = result.filter((tool) => tool.origin !== 'builtin');
    }

    // Filter by search query
    const query = normalizeTextInput(toolSearch.value).trim().toLowerCase();
    if (query) {
      result = result.filter(
        (tool) =>
          tool.name?.toLowerCase().includes(query) ||
          tool.description?.toLowerCase().includes(query),
      );
    }

    return result;
  });

  const toolSummary = computed<ToolSummary>(() => {
    const all = tools.value.filter((tool) => tool.registered !== false);
    return {
      total: all.length,
      active: all.filter((t) => t.active).length,
      inactive: all.filter((t) => !t.active).length,
    };
  });

  const parallelExecutionEnabled = computed(() =>
    tools.value.some((tool) => tool.parallel_execution_enabled),
  );

  /**
   * Toggle a tool's active state (optimistic update).
   */
  const toggleTool = async (
    tool: ToolItem,
    readonlyMessage: string,
    successMessage: string,
    errorMessage: string,
  ) => {
    if (tool.readonly) {
      toast(readonlyMessage, 'info');
      return;
    }
    if (pendingToolActions.has(tool.name)) return;
    pendingToolActions.add(tool.name);
    const previous = tool.active;
    tool.active = !tool.active;
    try {
      const res = await toolApi.setEnabled(tool.name, tool.active);
      if (res.data.status === 'ok') {
        tool.inactive_configured = !tool.active;
        toast(res.data.message || successMessage);
      } else {
        tool.active = previous;
        toast(res.data.message || errorMessage, 'error');
      }
    } catch (error) {
      tool.active = previous;
      toast(resolveErrorMessage(error, errorMessage), 'error');
    } finally {
      pendingToolActions.delete(tool.name);
    }
  };

  const toggleToolParallel = async (
    tool: ToolItem,
    enabled: boolean,
    successMessage: string,
    errorMessage: string,
  ) => {
    if (!tool.parallel_eligible || !tool.tool_id) {
      toast(tool.parallel_blocked_reason || errorMessage, 'info');
      return;
    }
    const actionKey = `parallel:${tool.tool_id}`;
    if (pendingToolActions.has(actionKey)) return;
    pendingToolActions.add(actionKey);
    const previous = tool.parallel_enabled;
    tool.parallel_enabled = enabled;
    try {
      const res = await toolApi.setParallel(tool.tool_id, enabled);
      if (res.data.status === 'ok') {
        toast(res.data.message || successMessage);
      } else {
        tool.parallel_enabled = previous;
        toast(res.data.message || errorMessage, 'error');
      }
    } catch (error) {
      tool.parallel_enabled = previous;
      toast(resolveErrorMessage(error, errorMessage), 'error');
    } finally {
      pendingToolActions.delete(actionKey);
    }
  };

  const toggleParallelExecution = async (
    enabled: boolean,
    successMessage: string,
    errorMessage: string,
  ) => {
    if (parallelExecutionPending) return;
    parallelExecutionPending = true;
    try {
      const res = await toolApi.setParallelEnabled(enabled);
      if (res.data.status === 'ok') {
        tools.value.forEach((tool) => {
          tool.parallel_execution_enabled = enabled;
        });
        toast(res.data.message || successMessage);
      } else {
        toast(res.data.message || errorMessage, 'error');
      }
    } catch (error) {
      toast(resolveErrorMessage(error, errorMessage), 'error');
    } finally {
      parallelExecutionPending = false;
    }
  };

  const deleteSavedToolSettings = async (
    tool: ToolItem,
    successMessage: string,
    errorMessage: string,
  ) => {
    if (tool.registered !== false || deletingSavedTools.value.has(tool.name)) {
      return;
    }
    deletingSavedTools.value.add(tool.name);
    try {
      const res = await toolApi.deleteSavedSettings(tool.name);
      if (res.data.status === 'ok') {
        tools.value = tools.value.filter(
          (item) => item.name !== tool.name || item.registered !== false,
        );
        toast(successMessage, 'success');
      } else {
        toast(res.data.message || errorMessage, 'error');
      }
    } catch (error) {
      toast(resolveErrorMessage(error, errorMessage), 'error');
    } finally {
      deletingSavedTools.value.delete(tool.name);
    }
  };

  return {
    toolSearch,
    showBuiltinTools,
    deletingSavedTools,
    filteredTools,
    toolSummary,
    parallelExecutionEnabled,
    toggleTool,
    toggleToolParallel,
    toggleParallelExecution,
    deleteSavedToolSettings,
  };
}
