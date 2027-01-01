---
search: false
---

<script setup>
import { onMounted } from 'vue';
import { withBase } from 'vitepress';

const destinations = {
  'registration-and-creation': 'chat-message.html#register-and-create',
  'register-and-create': 'chat-message.html#register-and-create',
  'register-and-create-the-component': 'chat-message.html#register-and-create',
  'choosing-the-host': 'index.html',
  'frontend': 'chat-message.html#frontend',
  'interaction-contract': 'chat-message.html#interaction-contract',
  'persistence-and-boundaries': 'chat-message.html#persistence-and-boundaries',
  'workbench-and-launcher-views': 'index.html',
  'fill-or-send-a-chat-message-from-a-resident-view':
    'chat-message.html#interaction-contract',
  'local-preference-storage': 'index.html'
};
onMounted(() => {
  const anchor = decodeURIComponent(window.location.hash.slice(1));
  window.location.replace(
    withBase(
      '/en/dev/star/guides/plugin-views/' +
        (destinations[anchor] || 'chat-message.html'),
    ),
  );
});
</script>

# Documentation Moved

The content is now organized under [Plugin Views](./plugin-views/index.md):

- [Plugin Views](./plugin-views/index.md)
- [Interactive Message Component](./plugin-views/chat-message.md)
