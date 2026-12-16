# Connect QQ Official Bot

QQ Official Bot is Tencent's official bot platform. It lets you connect bots to QQ group chats and private chats through official APIs.

AstrBot supports both WebSocket and Webhook. **Use WebSocket for new integrations**: it does not require a public HTTPS callback for QQ, and the WebUI supports one-click QR setup. Choose Webhook only when your deployment or application specifically requires QQ to call a public endpoint.

- [WebSocket Method (Recommended)](/en/platform/qqofficial/websockets)
- [Webhook Method](/en/platform/qqofficial/webhook)

## Streaming Replies

QQ C2C private chats support native streaming; group chats and guild channels do not. With streaming enabled, groups and channels follow the **Platforms Without Streaming Support** setting: **Real-time Segmented Reply** sends text at sentence-ending punctuation and flushes unfinished text before tool status messages; **Disable Streaming Response** sends each complete model reply after it is generated.

**Merge Agent Intermediate Messages** combines model replies from the same turn in non-streaming mode. It does not affect real-time segmented group replies. WebSocket and Webhook connections behave the same way.
