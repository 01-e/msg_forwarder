# 飞书网页版选择器实测

2026-11-27 在 Windows 测试环境中，通过 Playwright CDP 连接测试用 Chrome。扫码页、会话页和发送流程均来自当前页面。地址栏路径为 `/next/messenger/`，无查询串、片段或群 ID。以下选择器在本次会话的相应状态中匹配，类名是否跨飞书版本延续尚未验证。

样本见 [扫码登录](login_qr.html) · [会话布局](chat_layout.html) · [消息节点](messages_dom.html) · [输入与操作](composer_actions.html)。

## `FeishuPageProtocol`

| 方法 | 可用 DOM 与本次验证边界 |
| --- | --- |
| `open_chat(page, target_endpoint)` | 已打开会话的标题位于 `.chatContainer__headerWrapper .chatWindow_header_title > .chatWindow_chatName`。当前侧栏项 `[data-feed-active="true"]` 命中一项，显示标题与会话头一致，外层 `closest('[data-feed-id]')` 有 19 位数字键。只观察了当前项，尚未建立该数字与 `target_endpoint` 的对应关系，也未验证按 ID 打开会话。标题可用于人工确认。 |
| `probe(page)` | 扫码登录页用 `.passport-layout-web-login .login-content-container`，其下 `.new-scan-qrcode-container .newLogin_scan-QR-code > canvas` 在扫码时唯一可见。群内用唯一可见会话标题加 `.chatContainer_contentWrapper .messageContainer > .messageList .scroller` 判断实测就绪状态。账号表单、其他登录态和其他失效状态未覆盖。 |
| `observe(page)` | 可在 `.messageContainer > .messageList` 下定位 `.scroller_content > .list_items`，消息行用 `.messageList-row-wrapper .messageItem-wrapper[data-id]`，正文状态用 `.js-message-item`。编辑时原 ID 保留，保存后 `.message__content--reedit` 出现。撤回时原 ID 保留并出现 `.system-text`，原消息子树消失。发送短暂产生临时 ID，虚拟列表也会挂载和卸载既有行。初次基线、实时到达和虚拟列表重挂载仍需验证，单靠节点增删无法判定它们。 |
| `history(page, start_ms, end_ms)` | `.scroller` 的 `overflow-y` 计算值为 `auto`，可在当前会话内滚动。快照中的 `.message-timestamp` 只有时分。样本未发现 `datetime`、`title`、Unix 毫秒或可验证的绝对时间来源。`data-position` 是数字位置字段。一小时窗口的精确筛选及翻页边界尚未验证。 |
| `read_snapshot(page, reference)` | 以会话内 `.messageItem-wrapper[data-id="<id>"]` 为行作用域。稳定显示的消息中，外层 `data-id`、`.js-message-item[id]`、存在时的 `.MessageContextMenuTrigger[id]` 相同。按字符串处理 19 位数字，避免 JS `Number` 精度丢失。字段定位见下表。 |

### 消息字段

| 证据 | 当前样本的定位 |
| --- | --- |
| 原生行 ID | `.messageItem-wrapper[data-id]`。样本中的 `om_sample_…` 为脱敏别名。按行范围定位，避免选择重复的内部 `id`。 |
| 自己、他人 | `.js-message-item.message-self`、`.js-message-item.message-not-self`。自己的消息撤回后也出现 `message-not-self`，需要结合撤回提示和原 ID 判断。 |
| 发言人 | 有昵称时用 `.message-info-name`。连续消息及部分图片行省略昵称。本次消息节点未发现可验证的发言人 ID。引用昵称在 `.reply-header .referencePreviewTitle__name`。 |
| 行时间 | `.message-timestamp`。同一个类可能在 `.message-info` 内或消息左侧。实采格式 `HH:mm`，悬停未取得完整日期。 |
| 纯文本、换行和普通链接 | `.richTextContainer .text-only` 按 DOM 顺序读取正文及换行。实采换行是一个独立的 `.text-only` 文本节点。链接是 `a.rich-text-anchor[href]`，`baidu.com` 样本没有预览节点。 |
| 图片、图文 | 纯图 `.im-image-message .chat-image__wrapper img`。同气泡图文 `.post-message .richTextContainer` 内含正文与 `figure.rich-text-image img`。 |
| 引用 | `.reply-header .referencePreviewTitle__message` 取被引预览，当前正文来自同一行独立的 `.richTextContainer`。未覆盖原文不可读或已撤回的引用。 |
| 链接预览 | `.message-url-preview-container`，预览中可用 `.open-url-preview__element__text` 找到文字。内联的 `.open-url-preview-inline__title-light[data-href]` 有标题和链接属性，亦观察到外层锚点的 `href`。这次实测的是链接预览，飞书应用交互卡片未覆盖。 |
| 附件 | `.js-message-item.file-message .messageFile_filename`，外壳 `.messageFile_wrapper`。附件文件及其正文均未打开。 |
| 编辑、撤回 | 已编辑 `.message__content--reedit`。撤回保留 `.messageItem-wrapper[data-id]`，其中 `.system-text` 的文本表示撤回。普通系统消息也可能使用 `.system-text-background`。 |

### 图片读取

| 样本 | `src` 与 `currentSrc` | 原页面读取结果 |
| --- | --- | --- |
| 他人纯图 | 二者相同，`blob:` | `image/webp`，812 字节，281 × 500 |
| 自己纯图 | 二者相同，`data:image/png` | `image/png`，99 字节，32 × 32 |
| 自己图文 | 二者相同，`blob:` | `image/png`，99 字节，32 × 32 |

他人纯图起初只有外壳。滚动使该行可见后才出现 `img`。在同一页面中等待 `img` 和可用的 `currentSrc`，读取当前 `blob:` 或 `data:image/` 字节，避免把短期 blob URL 交给页面外的 HTTP 客户端。实测通过元素所在页面的 `fetch(currentSrc, {credentials: 'omit'})` 读取上述三张图，只记录类型、字节数和尺寸。图片字节未保存。尚未验证原图接口、签名 HTTPS 地址或已离开页面的 blob。相关凭据属性的值均已脱敏。

## `FeishuWebUI`

| 字段 | 可用 DOM 与本次验证边界 |
| --- | --- |
| `trusted_origins`, `home_url` | 只验证了当前站点为 HTTPS 的飞书页面，会话路径为 `/next/messenger/`。完整来源和起始 URL 需由部署配置提供，样本没有扩大可信来源列表。 |
| `login_urls`, `login_panel` | `login_panel` 可用 `.passport-layout-web-login .login-content-container`，扫码时可进一步匹配 `.new-scan-qrcode-container`。登录 URL 集合与账号表单切换状态未校准。 |
| `history_url` | 当前打开群的 URL 无群 ID，没有获得可按 ID 构造的历史 URL。 |
| `receipt_key` | 由部署提供的持久密钥，页面中无此配置字段。 |
| `account`, `conversation`, `identity_attr` | `.appNavbar .navHeader_avatarContainer` 是当前账号头像区，未见可核验的账号 ID。会话标题可定位，侧栏激活项的 `data-feed-id` 为数字键。尚未验证账号与会话共用的身份属性。 |
| `muted` | 未测试禁言会话，尚无实采候选。 |
| `separate_bubbles` | 普通上传走独立的 `.file-upload-reconfirm-modal`，确认后单独发图。展开后的 `.lark__editor-container--post` 支持同气泡图文。在本次样本中两种模式属于同一会话。 |
| `clear_draft`, `empty_draft` | 未观察到通用清空控件。空草稿同时出现 `.editor__custom--placeholder` 和 `.toolbar-item-submit-button.toolbar-item--disabled`。打开上传确认框也可能没有改动主草稿，两者不足以证明不存在待发文件。 |
| `composer` | 发送用 `.chatEditor .editor-kit-container[data-slate-editor="true"][contenteditable="true"]`。行内编辑用当前消息里的 `.lark__editor--reedit .editor-kit-container[contenteditable="true"]`。两者均通过浏览器输入实测。项目驱动的 `.fill()` 尚未对照验证。 |
| `upload`, `ready_draft` | 普通模式点击 `.toolbar-item-more-button button`，再点击 `.editor-more-panel .list-item:has(svg[data-icon="ImageOutlined"])`。展开模式点击 `.lark__editor-container--post .lark__editor--toolbar button:has(svg[data-icon="ImageOutlined"])`。两条路径都通过 `filechooser` 拿到 `input[type="file"][multiple]`，当时它未挂载到文档。普通模式用确认层预览判断待发，展开模式在编辑器内观察到 `img`，发送按钮处于可用状态。待发文件全部上传完成的通用标记尚未验证。 |
| `publish`, `file_selection_auto_sends` | 文字和同气泡图文用 `.chatEditor .toolbar-item-submit-button:not(.toolbar-item--disabled) button`。普通纯图用确认层 `.file-upload-reconfirm-modal .ud__modal__footer__btns` 内的「发送」按钮。两个上传分支选文件后都需要主动发送。未验证 Enter。 |
| `ticket`, `ticket_attr`, `acknowledged` | 未发现提交前生成的关联票据或只匹配服务端提交行的属性。实测纯文本刚出现时的 `data-id` 随后变为另一个值，随后稳定 ID 在编辑和撤回时保持一致。可见的新行本身不足以满足回执契约。 |
| `message`, `tombstone`, `message_id_attr` | 已显示消息和撤回占位都可按 `.messageItem-wrapper[data-id="<id>"]` 查找。正文或占位需进一步校验，`message_id_attr` 的实采候选为 `data-id`。尚未验证历史恢复后 ID 的稳定性或服务端归属。 |
| `author_attr`, `conversation_attr` | 消息侧别和昵称有可见 DOM，未观察到行级且可校验的作者 ID 或会话 ID。配置所需属性可用性尚未验证。 |
| `edit_open`, `edit_save`, `recall_action` | 右键点击自己目标行的 `.MessageContextMenuTrigger` 区域，页面级弹出菜单内有 `get_by_role('menuitem', name='编辑消息', exact=True)` 与同角色的「撤回」。实采 `data-menu-id` 分别以 `-REEDIT`、`-RECALL` 结尾，前缀动态生成。`.lark__editor--reedit .reedit__button` 内的「保存」已实测。撤回后直接出现同 ID 占位。现有驱动的行内 `.click()` 不能覆盖这次实测的右键加页面级菜单交互。 |
| `edit_denied`, `recall_denied` | 实采菜单项存在 `aria-disabled="false"`。未覆盖超时、权限拒绝、缺少菜单项等分支。 |

本次样本支持校准登录与会话探测、可见消息解析、图片读取，以及手动验证过的发送、编辑和撤回路径。原生发言人标识、绝对时间、会话身份、提交回执及历史范围仍缺少能填满现有接口契约的证据。
## 阶段 2.5 · 发言人、创建时间与提交回执

2026-11-27 在当前测试群补采。发言人和时间各对照了一条他人消息与一条自己的消息，发送时序来自一条新发的纯文本。以下只记录路径、值形态、比较结果和相对耗时。

### 发言人 ID

头像、昵称及消息行的常规属性中未找到可核验的作者 ID。当前构建的 DOM 节点带有 `__reactInternalInstance$<动态后缀>` 和 `__reactEventHandlers$<动态后缀>`。从 `.messageItem-wrapper` 的实例链沿两层 `return` 取得消息模型，在 `.js-message-item` 上沿三层 `return` 会读到同一对象。两条样本均验证下列路径。

```js
const key = Object.getOwnPropertyNames(row)
  .find(name => name.startsWith('__reactInternalInstance$'))
const message = row[key].return.return.memoizedProps.message
const senderId = message.getFromId()
const sourceCreatedMs = message.getCreateTime()
```

`getFromId()` 返回 19 位十进制字符串。两条样本返回不同值，可记为 `ou_sample_001` 和 `ou_sample_002`，实际值无 `ou_` 前缀。自己消息的值与头像实例链向上八层的 `memoizedProps.currentUserId` 一致，他人消息的值与其不同。`.message-avatar` 向上五层及 `.message-info-name` 向上七层也各有 `memoizedProps.id`，两者在这两条样本中均与 `getFromId()` 不等。该字段可作为本构建的内部发言人 ID 候选。未取得 OpenAPI `openId` 或验证它与内部数字 ID 的映射。React 字段和链长是私有实现，跨构建稳定性尚未验证。

### 绝对创建时间

`message.getCreateTime()` 在两条样本上返回 13 位数字型 Unix 毫秒值。转换为浏览器本地日期后，均与行上的 `HH:mm` 和时间组件的完整日期、时分秒一致。两条样本的毫秒余数均为零，已验证单位为毫秒，实测精度到秒。亚秒精度未验证。

`.message-timestamp` 及探查的近层节点没有 `title`、`datetime` 或 `aria-describedby`，实测两处时间节点均无法直接悬停。该节点的 `__reactInternalInstance$<动态后缀>` 沿五层 `return` 后，`memoizedProps.title` 是包含完整年月日和 `HH:mm:ss` 的字符串，未带时区。可交叉核对显示值，绝对时间直接取 `getCreateTime()`。

### 一次纯文本提交的 DOM 时序

发送前在当前消息列表挂载 `MutationObserver`，同步以约 10 ms 间隔采样。以发送按钮收到点击的时刻为起点，用唯一测试正文关联旧行与新行。临时行与稳定行各自的 `.messageItem-wrapper[data-id]`、`.js-message-item[id]` 和 `.MessageContextMenuTrigger[id]` 一致。

| 点击后 | 实测变化 |
| --- | --- |
| 约 64 ms | `childList` 新增临时行。`om_sample_010` 实值形态为 10 字符的非纯数字不透明字符串。行包含 `message-self`、`text-message`。未观察到明确的 `loading`、`pending`、`sending` 类或忙碌属性。 |
| 约 377 ms | 同一临时行出现 `.read-status-bar` 和 `.read-status-barUnRead`。临时 ID 仍在，阅读状态组件出现时尚未发生 ID 切换。 |
| 约 629 ms | `childList` 移除临时行并新增稳定行，距首次挂载约 565 ms。外层行、内部消息节点和菜单触发区都是新 DOM 对象。没有观测到原行 `data-id` 或 `id` 被原地改写。新 ID `om_sample_011` 的实值为 19 位十进制字符串，内部项新增 `message-me-read` 类。 |

稳定行在点击后约 6.8 秒的观察窗口末仍保持相同 ID。对 Task 23，这次可将同一次提交对应的临时行被替换、三个 ID 位置统一为稳定 ID，视为客户端确认候选。唯一测试正文只用于本次关联。未取得提交前票据、服务端确认响应或数据库落库证据，也未覆盖失败重试及并发同文案提交。单次约 629 ms 是页面观察值。

## 阶段 3 · 会话定位与发送、编辑关联

在两个授权测试群间双向切换。按完整 `data-feed-id` 点击其下的 `.a11y_feed_card_item`。随后 `data-feed-active="true"` 所在侧栏项、`.chatWindow_chatName` 实例向上六层的 `memoizedProps.chatId`、以及 `.chatEditorContainer` 向上一层的 `memoizedProps.chat._map.get("id")` 均与配置的 19 位数字字符串一致。两个群沿用 `/next/messenger/`。编辑器同层的 `currentUser` 模型可读 19 位账号 ID，在空群也成立。

消息模型的 `_map.get("message")` 提供消息实体。实体的 `_map.get("chatId")` 与当前群一致，`id` 与消息行 ID 一致。实体还提供 `cid`、`position`、`editVersion`、`editTimeMs` 和 `isRecalled`。消息模型的 `getFromId()` 可核验作者，`isLocal()`、`isSending()`、`isSuccess()` 和 `isFail()` 可核验行状态。

| 操作 | 实测关联 |
| --- | --- |
| 首次发送 | 约 47 ms 挂载临时行。其 10 字符 `data-id` 与实体 `cid` 相等，`isLocal()` 为真。约 525 ms 新行替换临时行，新行 ID 为 19 位数字，同一 `cid` 保留。新行的 `isSuccess()` 为真，`isLocal()`、`isSending()`、`isFail()` 均为假。群和作者在前后两个状态一致。 |
| 原地编辑 | 约 61 ms 编辑器关闭，已提交正文和版本仍是旧值。约 704 ms，同一位置的稳定 ID 和 `cid` 保留，正文更新，`editVersion` 从空值变为 1，`editTimeMs` 出现 13 位时间字符串。 |
| 已撤回样本 | 已撤回消息保留原 ID，实体的 `isRecalled` 为真，同时出现 `.system-text`。普通系统行也可含 `.system-text`，其 `isRecalled` 为假。 |
| 虚拟列表 | 同会话滚动前后，重叠消息的实体 `position` 保留，滚出视窗可卸载旧行。底部最后一个已加载实体的位置与会话模型的 `lastVisibleMessagePosition` 相等。延迟重定位会改变滚动偏移。 |

发送可用客户端 `cid` 关联临时与稳定行，编辑可按原稳定 ID 核验版本推进。服务器端持久化与跨构建稳定性未验证。本次只保留相对耗时和匿名化字段形态。

## 2026-12-17 隔离副本侧栏实采（仅保留结构）

以只读挂载的 Profile 复制到临时内存目录，打开已登记消息入口，未点击会话、发送或退出登录。侧栏 .scroller.feed-main-list.a11y_feed_main_list.lark_feedMainList 高 660，内容高 1622，单行约 62，挂载数量随渲染变化（13、21）。[data-feed-id] .a11y_feed_card_item 的 React 上溯 4 层 value.feedId 与容器一致。卡片 .avatarWithBadge 上溯 5 层 preview.id 同值，preview.name 为标题，不读摘要。preview.chatType 为 2 的群观察到 chatMode 1 和 3 两种模式，1 的单聊包含 isBot 为 true 的「机器人」。另有 isBot 为 false 的助手，标题含「助手」且 .ud__tag__content 标记「官方」。其他实测字段有 isAgentBot、isNexusAgentBot。助手卡片有 [data-icon=EditContinueOutlined] 和 preview.parsedDraft 字段。判型只作显示，不作为发送依据。
