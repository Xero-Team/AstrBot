import { defineConfig } from 'vitepress';
import markdownItKatexModule from '@vscode/markdown-it-katex';
import { head } from './config/head';

const markdownItKatex = markdownItKatexModule.default ?? markdownItKatexModule;

const isDevCommand = process.argv.includes('dev');
const docsBase =
  process.env.ASTRBOT_DOCS_BASE ?? (isDevCommand ? '/' : '/help/');
const normalizedDocsBase = docsBase.endsWith('/') ? docsBase : `${docsBase}/`;

// https://vitepress.dev/reference/site-config
export default defineConfig({
  base: normalizedDocsBase,
  title: 'AstrBot',
  description: 'Documentation for the current Xero-Team AstrBot fork',
  head: head(normalizedDocsBase),

  rewrites: {
    'zh/:rest*': ':rest*',
  },

  markdown: {
    config: (md) => {
      md.use(markdownItKatex, { throwOnError: false });
    },
  },

  lastUpdated: true,

  vite: {
    build: {
      chunkSizeWarningLimit: 1000,
    },
  },

  locales: {
    root: {
      label: '简体中文',
      lang: 'zh-Hans',
      themeConfig: {
        nav: [
          { text: 'GitHub', link: 'https://github.com/Xero-Team/AstrBot' },
          { text: 'HTTP API', link: '/scalar.html' },
        ],
        sidebar: [
          {
            text: '简介',
            items: [
              { text: '关于 AstrBot', link: '/what-is-astrbot' },
              { text: '社区', link: '/community' },
              { text: '常见问题', link: '/faq' },
            ],
          },
          {
            text: '部署',
            base: '/deploy',
            collapsed: false,
            items: [
              { text: '源码部署', link: '/astrbot/cli' },
              { text: 'Docker 部署', link: '/astrbot/docker' },
              { text: '备份与恢复', link: '/astrbot/backup' },
            ],
          },
          {
            text: '接入消息平台',
            base: '/platform',
            items: [
              {
                text: '快速接入指南',
                link: '/start',
              },
              {
                text: 'QQ 官方机器人',
                link: '/qqofficial',
                collapsed: true,
                items: [
                  {
                    text: 'Websockets 方式(推荐)',
                    link: '/qqofficial/websockets',
                  },
                  { text: 'Webhook 方式', link: '/qqofficial/webhook' },
                ],
              },
              {
                text: 'NapCat',
                link: '/napcat',
              },
              {
                text: 'OneBot v11',
                link: '/aiocqhttp',
              },
              { text: '企微应用', link: '/wecom' },
              { text: '企微智能机器人', link: '/wecom_ai_bot' },
              { text: '微信公众号', link: '/weixin-official-account' },
              { text: '个人微信', link: '/weixin_oc' },
              { text: '飞书', link: '/lark' },
              { text: '钉钉', link: '/dingtalk' },
              { text: 'Telegram', link: '/telegram' },
              { text: 'LINE', link: '/line' },
              { text: 'Slack', link: '/slack' },
              { text: 'Mattermost', link: '/mattermost' },
              { text: 'Misskey', link: '/misskey' },
              { text: 'Discord', link: '/discord' },
              { text: 'KOOK', link: '/kook' },
              {
                text: 'Satori',
                base: '/platform/satori',
                collapsed: true,
                items: [
                  { text: '接入 Satori', link: '/guide' },
                  { text: '使用 server-satori', link: '/server-satori' },
                ],
              },
              {
                text: '社区提供',
                collapsed: false,
                items: [
                  { text: 'Matrix', link: '/matrix' },
                  { text: 'VoceChat', link: '/vocechat' },
                ],
              },
            ],
          },
          {
            text: '接入 AI',
            base: '/providers',
            items: [
              {
                text: '模型提供商',
                link: '/start',
                collapsed: true,
                items: [
                  { text: '服务提供商配置', link: '/llm' },
                  {
                    text: '自定义模型参数',
                    base: '/config',
                    link: '/model-config',
                  },
                  { text: 'MiraRouter', link: '/mirarouter' },
                  { text: '胜算云', link: '/shengsuanyun' },
                  { text: 'IkunCode', link: '/ikuncode' },
                  { text: 'DeepSeek TTS', link: '/deepseek-tts' },
                  { text: 'DeepSeek STT', link: '/deepseek-stt' },
                  { text: 'Ollama', link: '/provider-ollama' },
                  { text: 'LMStudio', link: '/provider-lmstudio' },
                ],
              },
              {
                text: '⚙️ Agent 执行器',
                link: '/agent-runners',
                collapsed: false,
                items: [
                  {
                    text: '内置 Agent 执行器',
                    link: '/agent-runners/astrbot-agent-runner',
                  },
                  { text: 'Dify', link: '/agent-runners/dify' },
                  { text: '扣子 Coze', link: '/agent-runners/coze' },
                  { text: '阿里云百炼应用', link: '/agent-runners/dashscope' },
                  { text: 'DeerFlow', link: '/agent-runners/deerflow' },
                ],
              },
            ],
          },
          {
            text: '使用',
            base: '/use',
            items: [
              { text: 'WebUI', link: '/webui' },
              { text: '配置文件', link: '/config-profiles' },
              { text: '群聊何时会理我', link: '/group-wake' },
              { text: '授权管理', link: '/authorization' },
              { text: '平台处理', link: '/platform-settings' },
              { text: 'CLI 指令', link: '/cli' },
              { text: '插件', link: '/plugin' },
              { text: '内置指令', link: '/command' },
              { text: '工具使用 Tools', link: '/function-calling' },
              { text: '技能 Skills', link: '/skills' },
              { text: 'Prompt 提示词设定', link: '/prompt' },
              { text: '长期记忆', link: '/long-term-memory' },
              { text: '群聊上下文感知', link: '/group-chat-context' },
              { text: '语音 STT / TTS', link: '/speech' },
              { text: '使用电脑能力', link: '/computer' },
              { text: 'SubAgent 编排', link: '/subagent' },
              { text: '主动型 Agent 能力', link: '/proactive-agent' },
              { text: 'MCP', link: '/mcp' },
              {
                text: '网页搜索',
                link: '/websearch',
                collapsed: true,
                items: [
                  { text: 'SerpApi', link: '/websearch/serpapi' },
                  { text: 'DeepSeek Search API', link: '/websearch/deepseek' },
                ],
              },
              { text: '知识库', link: '/knowledge-base' },
              { text: '自定义规则', link: '/custom-rules' },
              { text: 'Agent 执行器', link: '/agent-runner' },
              { text: '统一 Webhook 模式', link: '/unified-webhook' },
              { text: '自动上下文压缩', link: '/context-compress' },
            ],
          },
          {
            text: '开发',
            base: '/dev',
            collapsed: true,
            items: [
              { text: '项目架构', link: '/architecture' },
              { text: 'BTW 双循环设计', link: '/btw-dual-loop' },
              { text: '持久化升级与迁移', link: '/persistence-upgrades' },
              { text: '源码开发', link: '/development' },
              { text: 'Linux 开发环境', link: '/linux' },
              {
                text: '插件开发',
                base: '/dev/star',
                collapsed: true,
                items: [
                  { text: '🌠 从这里开始', link: '/plugin-new' },
                  { text: '最小实例', link: '/guides/simple' },
                  {
                    text: '接收消息事件',
                    link: '/guides/listen-message-event',
                  },
                  { text: '发送消息', link: '/guides/send-message' },
                  {
                    text: '插件可视化视图',
                    collapsed: true,
                    items: [
                      { text: '概览', link: '/guides/plugin-views/' },
                      {
                        text: '交互式消息组件',
                        link: '/guides/plugin-views/chat-message',
                      },
                    ],
                  },
                  { text: '插件配置', link: '/guides/plugin-config' },
                  { text: '插件国际化', link: '/guides/plugin-i18n' },
                  {
                    text: 'Dashboard 扩展',
                    link: '/plugin-dashboard-extension',
                  },
                  { text: '调用 AI', link: '/guides/ai' },
                  { text: '存储', link: '/guides/storage' },
                  { text: '文转图', link: '/guides/html-to-pic' },
                  { text: '会话控制器', link: '/guides/session-control' },
                  { text: 'OneBot 插件 API', link: '/guides/onebot' },
                  { text: '杂项', link: '/guides/other' },
                ],
              },
              {
                text: '插件市场规范',
                base: '/dev/plugin-market',
                collapsed: true,
                items: [
                  { text: '版本列表', link: '/' },
                  { text: '2026-11-25', link: '/2026-11-25' },
                  { text: '2026-06-27', link: '/2026-06-27' },
                ],
              },
              {
                text: '接入平台适配器',
                link: '/plugin-platform-adapter',
              },
              {
                text: 'AstrBot HTTP API',
                link: '/openapi',
              },
              {
                text: 'AstrBot 配置文件',
                link: '/astrbot-config',
              },
            ],
          },
          {
            text: '其他',
            base: '/others',
            collapsed: true,
            items: [
              { text: '异常诊断', link: '/diagnostics' },
              { text: 'IPv6', link: '/ipv6' },
              {
                text: '插件下载不了?试试自建 GitHub 加速服务',
                link: '/github-proxy',
              },
            ],
          },
          {
            text: '社区活动',
            base: '/community-events',
            collapsed: false,
            items: [{ text: '开源之夏 2025（上游）', link: '/ospp-2025' }],
          },
        ],
        outline: {
          level: 'deep',
          label: '目录',
        },
        darkModeSwitchLabel: '切换日光/暗黑模式',
        sidebarMenuLabel: '文章',
        returnToTopLabel: '返回顶部',
        docFooter: {
          prev: '上一篇',
          next: '下一篇',
        },
        editLink: {
          pattern:
            'https://github.com/Xero-Team/AstrBot/edit/master/docs/:path',
          text: '发现文档有问题？在 GitHub 上编辑此页',
        },
        logo: '/favicon.svg',
        socialLinks: [
          { icon: 'github', link: 'https://github.com/Xero-Team/AstrBot' },
        ],
      },
    },
    en: {
      label: 'English',
      lang: 'en-US',
      themeConfig: {
        nav: [
          { text: 'GitHub', link: 'https://github.com/Xero-Team/AstrBot' },
          { text: 'HTTP API', link: '/scalar.html' },
        ],
        sidebar: [
          {
            text: 'Introduction',
            items: [
              { text: 'What is AstrBot', link: '/en/what-is-astrbot' },
              { text: 'Community', link: '/en/community' },
              { text: 'FAQ', link: '/en/faq' },
            ],
          },
          {
            text: 'Deployment',
            base: '/en/deploy',
            collapsed: false,
            items: [
              { text: 'Source Deployment', link: '/astrbot/cli' },
              { text: 'Docker', link: '/astrbot/docker' },
              { text: 'Backup and restore', link: '/astrbot/backup' },
            ],
          },
          {
            text: 'Messaging Platforms',
            base: '/en/platform',
            collapsed: false,
            items: [
              {
                text: 'Quick Start',
                link: '/start',
              },
              {
                text: 'QQ Official Bot',
                link: '/qqofficial',
                collapsed: true,
                items: [
                  { text: 'Websockets', link: '/qqofficial/websockets' },
                  { text: 'Webhook', link: '/qqofficial/webhook' },
                ],
              },
              {
                text: 'NapCat',
                link: '/napcat',
              },
              {
                text: 'OneBot v11',
                link: '/aiocqhttp',
              },
              { text: 'WeCom Application', link: '/wecom' },
              { text: 'WeCom AI Bot', link: '/wecom_ai_bot' },
              {
                text: 'WeChat Official Account',
                link: '/weixin-official-account',
              },
              { text: 'Personal WeChat', link: '/weixin_oc' },
              { text: 'Lark', link: '/lark' },
              { text: 'DingTalk', link: '/dingtalk' },
              { text: 'Telegram', link: '/telegram' },
              { text: 'LINE', link: '/line' },
              { text: 'Slack', link: '/slack' },
              { text: 'Mattermost', link: '/mattermost' },
              { text: 'Misskey', link: '/misskey' },
              { text: 'Discord', link: '/discord' },
              { text: 'KOOK', link: '/kook' },
              {
                text: 'Satori',
                base: '/en/platform/satori',
                collapsed: true,
                items: [
                  { text: 'Connect Satori', link: '/guide' },
                  { text: 'Using server-satori', link: '/server-satori' },
                ],
              },
              {
                text: 'Community-provided',
                collapsed: false,
                items: [
                  { text: 'Matrix', link: '/matrix' },
                  { text: 'VoceChat', link: '/vocechat' },
                ],
              },
            ],
          },
          {
            text: 'AI Integration',
            base: '/en/providers',
            collapsed: false,
            items: [
              {
                text: 'Model Providers',
                link: '/start',
                collapsed: true,
                items: [
                  { text: 'Provider Configuration', link: '/llm' },
                  {
                    text: 'Custom model parameters',
                    base: '/en/config',
                    link: '/model-config',
                  },
                  { text: 'MiraRouter', link: '/mirarouter' },
                  { text: 'ShengSuanYun', link: '/shengsuanyun' },
                  { text: 'IkunCode', link: '/ikuncode' },
                  { text: 'DeepSeek TTS', link: '/deepseek-tts' },
                  { text: 'DeepSeek STT', link: '/deepseek-stt' },
                  { text: 'Ollama', link: '/provider-ollama' },
                  { text: 'LMStudio', link: '/provider-lmstudio' },
                ],
              },
              {
                text: '⚙️ Agent Runners',
                link: '/agent-runners',
                collapsed: false,
                items: [
                  {
                    text: 'Built-in Agent Runner',
                    link: '/agent-runners/astrbot-agent-runner',
                  },
                  { text: 'Dify', link: '/agent-runners/dify' },
                  { text: 'Coze', link: '/agent-runners/coze' },
                  { text: 'Alibaba Bailian', link: '/agent-runners/dashscope' },
                  { text: 'DeerFlow', link: '/agent-runners/deerflow' },
                ],
              },
            ],
          },
          {
            text: 'Usage',
            base: '/en/use',
            collapsed: true,
            items: [
              { text: 'WebUI', link: '/webui' },
              { text: 'Configuration profiles', link: '/config-profiles' },
              { text: 'When the bot replies in groups', link: '/group-wake' },
              { text: 'Authorization', link: '/authorization' },
              { text: 'Platform handling', link: '/platform-settings' },
              { text: 'CLI Commands', link: '/cli' },
              { text: 'Plugins', link: '/plugin' },
              { text: 'Built-in Commands', link: '/command' },
              { text: 'Tool Use', link: '/function-calling' },
              { text: 'Skills', link: '/skills' },
              { text: 'Prompts', link: '/prompt' },
              { text: 'Long-term Memory', link: '/long-term-memory' },
              {
                text: 'Group Chat Context Awareness',
                link: '/group-chat-context',
              },
              { text: 'Speech STT / TTS', link: '/speech' },
              { text: 'Computer Use', link: '/computer' },
              { text: 'SubAgent Orchestration', link: '/subagent' },
              { text: 'Proactive Tasks', link: '/proactive-agent' },
              { text: 'MCP', link: '/mcp' },
              {
                text: 'Web Search',
                link: '/websearch',
                collapsed: true,
                items: [
                  { text: 'SerpApi', link: '/websearch/serpapi' },
                  { text: 'DeepSeek Search API', link: '/websearch/deepseek' },
                ],
              },
              { text: 'Knowledge Base', link: '/knowledge-base' },
              { text: 'Custom Rules', link: '/custom-rules' },
              { text: 'Agent Runner', link: '/agent-runner' },
              { text: 'Unified Webhook Mode', link: '/unified-webhook' },
              { text: 'Auto Context Compression', link: '/context-compress' },
            ],
          },
          {
            text: 'Development',
            base: '/en/dev',
            collapsed: true,
            items: [
              { text: 'Architecture', link: '/architecture' },
              { text: 'BTW Dual-Loop Design', link: '/btw-dual-loop' },
              {
                text: 'Persistence Upgrade and Migration',
                link: '/persistence-upgrades',
              },
              { text: 'Source Development', link: '/development' },
              { text: 'Linux Development', link: '/linux' },
              {
                text: 'Plugin Development',
                base: '/en/dev/star',
                collapsed: true,
                items: [
                  { text: '🌠 Getting Started', link: '/plugin-new' },
                  { text: 'Minimal Example', link: '/guides/simple' },
                  {
                    text: 'Listen to Message Events',
                    link: '/guides/listen-message-event',
                  },
                  { text: 'Send Messages', link: '/guides/send-message' },
                  {
                    text: 'Plugin Views',
                    collapsed: true,
                    items: [
                      { text: 'Overview', link: '/guides/plugin-views/' },
                      {
                        text: 'Interactive message component',
                        link: '/guides/plugin-views/chat-message',
                      },
                    ],
                  },
                  {
                    text: 'Plugin Configuration',
                    link: '/guides/plugin-config',
                  },
                  {
                    text: 'Plugin Internationalization',
                    link: '/guides/plugin-i18n',
                  },
                  {
                    text: 'Dashboard Extensions',
                    link: '/plugin-dashboard-extension',
                  },
                  { text: 'AI', link: '/guides/ai' },
                  { text: 'Storage', link: '/guides/storage' },
                  { text: 'HTML to Image', link: '/guides/html-to-pic' },
                  { text: 'Session Control', link: '/guides/session-control' },
                  { text: 'OneBot Plugin API', link: '/guides/onebot' },
                  { text: 'Miscellaneous', link: '/guides/other' },
                ],
              },
              {
                text: 'Plugin Market Specification',
                base: '/en/dev/plugin-market',
                collapsed: true,
                items: [
                  { text: 'Versions', link: '/' },
                  { text: '2026-11-25', link: '/2026-11-25' },
                  { text: '2026-06-27', link: '/2026-06-27' },
                ],
              },
              {
                text: 'Platform Adapter Integration',
                link: '/plugin-platform-adapter',
              },
              {
                text: 'AstrBot HTTP API',
                link: '/openapi',
              },
              {
                text: 'AstrBot Configuration File',
                link: '/astrbot-config',
              },
            ],
          },
          {
            text: 'Others',
            base: '/en/others',
            collapsed: true,
            items: [
              { text: 'Diagnostics', link: '/diagnostics' },
              { text: 'IPv6', link: '/ipv6' },
              { text: 'GitHub mirrors', link: '/github-proxy' },
            ],
          },
          {
            text: 'Open Source Summer',
            base: '/en/community-events',
            collapsed: true,
            items: [{ text: 'OSPP 2025 (upstream)', link: '/ospp-2025' }],
          },
        ],
        outline: {
          level: 'deep',
          label: 'On this page',
        },
        darkModeSwitchLabel: 'Toggle dark mode',
        sidebarMenuLabel: 'Menu',
        returnToTopLabel: 'Return to top',
        docFooter: {
          prev: 'Previous',
          next: 'Next',
        },
        editLink: {
          pattern:
            'https://github.com/Xero-Team/AstrBot/edit/master/docs/:path',
          text: 'Edit this page on GitHub',
        },
        logo: '/favicon.svg',
        socialLinks: [
          { icon: 'github', link: 'https://github.com/Xero-Team/AstrBot' },
        ],
      },
    },
  },

  themeConfig: {
    search: {
      provider: 'local',
      options: {
        locales: {
          root: {
            translations: {
              button: {
                buttonText: '搜索文档',
                buttonAriaLabel: '搜索文档',
              },
              modal: {
                noResultsText: '无法找到相关结果',
                resetButtonTitle: '清除查询条件',
                footer: {
                  selectText: '选择',
                  navigateText: '切换',
                  closeText: '关闭',
                },
              },
            },
          },
        },
      },
    },
  },
});
