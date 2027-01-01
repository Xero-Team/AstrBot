---
search: false
---

<script setup>
import { onMounted } from 'vue';
import { withBase } from 'vitepress';

const destinations = {
  '注册与创建': 'chat-message.html#register-and-create',
  '注册并创建': 'chat-message.html#register-and-create',
  '选择展示位置': 'index.html',
  '前端': 'chat-message.html#frontend',
  '交互数据与回复': 'chat-message.html#interaction-contract',
  '历史、并发与限制': 'chat-message.html#persistence-and-boundaries',
  '工作台与常驻视图': 'index.html',
  '从常驻视图填入或发送消息': 'chat-message.html#interaction-contract',
  '本地偏好存储': 'index.html'
};
onMounted(() => {
  const anchor = decodeURIComponent(window.location.hash.slice(1));
  window.location.replace(
    withBase(
      '/dev/star/guides/plugin-views/' +
        (destinations[anchor] || 'chat-message.html'),
    ),
  );
});
</script>

# 文档已调整

内容已按使用场景整理到[插件可视化视图](./plugin-views/index.md)：

- [插件可视化视图](./plugin-views/index.md)
- [交互式消息组件](./plugin-views/chat-message.md)
