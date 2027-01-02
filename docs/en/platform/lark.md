# Connecting to Lark

## Supported Message Types

| Message Type | Receive Support | Send Support | Notes                                                                |
| ------------ | --------------- | ------------ | -------------------------------------------------------------------- |
| Text         | Yes             | Yes          |                                                                      |
| Image        | Yes             | Yes          |                                                                      |
| Voice        | Yes             | Yes          | Received audio is converted to WAV; sent audio is converted to Opus. |
| Video        | Yes             | Yes          | Sent video is converted to MP4.                                      |
| File         | Yes             | Yes          |                                                                      |

Rich-text (`post`) messages parse text, links, mentions, images, media,
`code_block` (as fenced code), `emotion` (as `[emoji_type]`), `hr` (as `---`),
and `md` tags. Unsupported message types (`sticker`, `interactive`, `share_chat`,
`share_user`, `system`, and `merge_forward`) degrade to readable placeholders
such as `[sticker]` or `[merged forward]`. Unknown message types are logged and
skipped instead of entering the pipeline as empty events.

Quoted messages are parsed with their text, images, videos, and files. Outbound
quotes work both for `platform_settings.reply_with_quote` and for cross-session
or proactive messages that carry a `Reply` component. Proactive `Reply` targets
are verified against the destination chat; a quote from another chat is ignored
so the message still reaches the requested session. When an inbound message
belongs to a Lark thread, replies stay in that thread and target its root
message.

Lark allows images up to 10 MB and files, audio, and video up to 30 MB. The
adapter checks the size before uploading and sends a visible notice such as
`[image too large (max 10 MB)]` instead of silently dropping the attachment.

Lark permissions decide which group messages reach AstrBot. Whether the built-in
AI responds is still governed by the active profile's `llm_access.group`,
`llm_access.reply_to_bot`, and prefix settings; an @ mention is not an
independent AI-admission policy.

Proactive message push: Supported.

Streaming output: Supported. You must enable the `Create and update cards (cardkit:card:write)` permission for your app in the Lark Developer Console.
If the final streaming update fails, AstrBot sends the text that was not shown
as a normal message, and card cleanup retries are bounded.

Event subscriptions: In addition to `im.message.receive_v1`, the adapter handles
message recall, reaction created/deleted, message read, chat member user/bot
added/deleted/withdrawn, chat updated/disbanded, bot p2p chat entered, and
`card.action.trigger`. These notification events enter the AstrBot pipeline as
passthrough events with extras such as `lark_event_type`; they never run
commands or LLM turns and are not persisted to group message history. Chat and
member events also invalidate the cached chat details. Plugins must opt in with
`@filter.platform_notice()` or `@filter.platform_notice("im.message.recalled_v1")`;
ordinary message handlers, including `EventMessageType.ALL`, do not receive
notification events.

The Lark client version must be >= 7.20. Lower versions only display the title and an upgrade prompt.

## Creating a Bot

Lark supports two setup methods: one-click QR creation in AstrBot, or manually creating a custom enterprise app in the Lark Developer Console.

### Option 1: One-click QR Creation

Open the AstrBot management panel, click `Bots` in the left sidebar, click `+ Create Bot`, and select `lark`.

Under `Creation Method`, select `One-click QR Creation`, choose the China or international edition as needed, then scan the QR code with the Lark mobile app and confirm. After creation succeeds, AstrBot automatically fills in the app's `app_id`, `app_secret`, and domain configuration.

> [!IMPORTANT]
> Lark only pushes bot mentions to AstrBot by default in group chats. To receive
> all group messages, enable `im:message.group_msg` in the Lark Developer
> Console. Receiving a message does not by itself make the built-in AI answer;
> configure the active profile's group-access policy separately.
>
> Replace `<APP_ID>` in the URL below with your Lark app ID, then open it to jump to the permission enablement page:
>
> To find the App ID, go back to AstrBot's `Bots` page, find the Lark bot you just created, click `Edit`, and check the dialog that opens.
>
> ```text
> https://open.feishu.cn/app/<APP_ID>/auth?q=contact:contact.base:readonly,contact:user.base:readonly,im:message,im:message.p2p_msg:readonly,im:message.group_at_msg:readonly,im:message.group_msg,im:message:send_as_bot,im:resource,cardkit:card:write&op_from=openapi&token_type=tenant
> ```

After QR creation succeeds, continue checking the event subscription, permissions, version release, and group installation steps below.

### Option 2: Manual Creation

Navigate to the [Developer Console](https://open.feishu.cn/app) and create a custom enterprise application.

![Create Custom Enterprise Application](https://files.astrbot.app/docs/source/images/lark/image.png)

Add the Bot capability to your application.

![Add Bot Capability](https://files.astrbot.app/docs/source/images/lark/image-1.png)

Click on "Credentials & Basic Info" to obtain your app_id and app_secret.

![Get app_id and app_secret](https://files.astrbot.app/docs/source/images/lark/image-4.png)

## Configuring AstrBot

1. Access the AstrBot management panel
2. Click on `Bots` in the left sidebar
3. In the right panel, click `+ Create Bot`
4. Select `lark`
5. If you want AstrBot to create the app for you, select `One-click QR Creation` and complete the scan. If you already created the app yourself, select `Manual Creation`

Fill in the configuration fields as follows:

- ID: Choose any identifier to distinguish between different messaging platform instances
- Enable: Check this option
- app_id: The app_id you obtained earlier
- app_secret: The app_secret you obtained earlier

For the domain field, if you're using Lark China, keep the default value. If you're using Lark International, set it to `https://open.larksuite.com`. If you're using a self-hosted enterprise Lark instance, enter your Lark instance's domain.

For the subscription method, `socket` uses a long connection subscription approach, while `webhook` sends events to your developer server and requires a public server. Generally, `socket` is recommended. However, if you're using Lark International or a self-hosted Lark instance, choose `webhook`. The subsequent configuration steps will differ accordingly.

If you selected the `webhook` method, navigate to the Lark Developer Console, click on "Events & Callbacks," then "Encryption Policy," and fill in the Encrypt Key. Webhook mode requires at least one of `lark_encrypt_key` or `lark_verification_token`; AstrBot refuses to start the adapter when both are empty. Setting the Encrypt Key is strongly recommended because it verifies and encrypts callbacks. Copy the `Encrypt Key` and `Verification Token` to the corresponding `lark_encrypt_key` and `lark_verification_token` fields in AstrBot's configuration.

Click `Save`.

## Setting up Callbacks and Permissions

The following steps vary depending on the subscription method you selected above. Please proceed to the corresponding section based on your choice.

### `socket` Long Connection Method

After the connection is established, socket mode stays running and sends periodic heartbeats to keep the Lark connection alive. If the initial connection fails, AstrBot logs the error and exits the adapter instead of running heartbeats without a connection. Check the network, domain, `app_id`, and `app_secret` settings, then restart.

Next, click on "Events & Callbacks," select "Receive events using long connection," and click Save. **If the previous step didn't start successfully, you won't be able to save here.**

![Configure Events & Callbacks](https://files.astrbot.app/docs/source/images/lark/image-6.png)

### `webhook` Send Events to Developer Server Method

> [!TIP]
> To make better use of this method, please refer to [Unified Webhook Mode](/en/use/unified-webhook) for the necessary configuration.

After clicking `Save`, the bot card will display "View Webhook URL." Click to view and copy the callback URL.

![](https://files.astrbot.app/docs/source/images/lark/webhook.png)

Next, return to Lark's Events & Callbacks page, click "Event Configuration," select "Send events to developer server," enter the callback URL you just copied as the "Request URL," and click Save. If everything is correct, no errors will appear.

### Setting up Events

After completing the event configuration in the previous step, click "Add Event," navigate to "Messages & Groups," scroll down to find `Receive Message` (`im.message.receive_v1`), and add it.

To receive recall, reaction, read-receipt, chat membership, or chat metadata notifications, also add `im.message.recalled_v1`, `im.message.reaction.created_v1`, `im.message.reaction.deleted_v1`, `im.message.message_read_v1`, `im.chat.member.user.added_v1`, `im.chat.member.user.deleted_v1`, `im.chat.member.user.withdrawn_v1`, `im.chat.member.bot.added_v1`, `im.chat.member.bot.deleted_v1`, `im.chat.updated_v1`, `im.chat.disbanded_v1`, and `im.chat.access_event.bot_p2p_chat_entered_v1`. Enable the `card.action.trigger` callback in the callback configuration. When using these events, confirm that `im:message:readonly`, `im:message.reactions:read`, and `im:chat:readonly` permissions are enabled; plugins must subscribe with `@filter.platform_notice(...)` because ordinary message handlers do not receive notification events.

![Add Event](https://files.astrbot.app/docs/source/images/lark/image-7.png)

Click to enable the following permissions.

![Enable Permissions](https://files.astrbot.app/docs/source/images/lark/image-8.png)

Then click the `Save` button at the top.

Next, click on "Permission Management," click "Enable Permissions," and enter `im:message:send,im:message,im:message:send_as_bot`. Add the filtered permissions.

Enter `im:resource:upload,im:resource` again to enable image upload permissions.

Enable `contact:contact.base:readonly` and `contact:user.base:readonly` so private-message senders can be shown by their display names.

For private-message delivery, AstrBot remembers the chat ID from the inbound conversation. If Lark rejects a private open-ID send, the message is retried to that chat ID; a successful first delivery is not sent twice.

If you want to use the bot in group chats, additionally enable `im:message.group_at_msg:readonly` and `im:message.group_msg`.

> [!TIP]
> Apps created through one-click QR creation receive bot mentions by default. To receive every group message, make sure `im:message.group_msg` is enabled. You can also use the permission URL above to quickly open the corresponding page. Configure `llm_access` separately when you want the built-in AI to answer those messages.

If you want to use streaming output, additionally enable `Create and update cards (cardkit:card:write)`.

The final set of permissions should look like this:

![Final Permissions](https://files.astrbot.app/docs/source/images/lark/image-11.png)

## Creating a Version

Create a new version.

![Create Version](https://files.astrbot.app/docs/source/images/lark/image-2.png)

Fill in the version number, update notes, and visibility scope, then click Save and confirm the release.

## Adding the Bot to a Group

Open the Lark app (the web version doesn't support adding bots), enter a group chat, click the button in the upper right corner → Group Bots → Add Bot.

Search for the bot you just created. For example, if you created the `AstrBot` bot as shown in this tutorial:

![Add Bot](https://files.astrbot.app/docs/source/images/lark/image-9.png)

## 🎉 All Done

Send a `/help` command in the group, and the bot will respond.

![Success](https://files.astrbot.app/docs/source/images/lark/image-13.png)
