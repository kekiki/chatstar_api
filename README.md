# ChatStar API

A lightweight FastAPI service for user authentication and profile access.

## R2 资源域名与录播播放

API 和管理后台使用相同配置（请将示例换成实际地址）：

```dotenv
R2_PUBLIC_DOMAIN=https://media-new.example.com
MEDIA_PLAYBACK_BASE_URL=https://media-new.example.com
MEDIA_LEGACY_BASE_URLS=https://media-old.example.com,https://older.example.com/video-prefix
```

- `R2_PUBLIC_DOMAIN`：头像、封面、普通媒体、新上传资源等的公开访问地址。它不同于用于 S3 上传的 `R2_ENDPOINT`。如果视频与图片同域，可以不设置 `MEDIA_PLAYBACK_BASE_URL`。
- `MEDIA_PLAYBACK_BASE_URL`：可选，模拟通话和录播的独立播放地址。未设置时使用 `R2_PUBLIC_DOMAIN`。全站换域名时改 `R2_PUBLIC_DOMAIN`，若显式设置了播放域名也同步修改；重启两个服务。旧域名仍需保留在兼容名单（包括实际用过的临时 `r2.dev`）。
- `MEDIA_LEGACY_BASE_URLS`：可选、逗号分隔，只填写指向同一批 R2 对象的旧 URL 前缀，必须带协议；旧地址若同时有 HTTP 和 HTTPS 版，需分别配置。当前 `R2_PUBLIC_DOMAIN` 也可识别为来源。带查询参数/片段的地址和未匹配的第三方链接原样保留，不自动改写。
- 读接口会将匹配旧域名的头像、封面、普通媒体和聊天资源换成当前资源域名，不修改这些数据库记录。对象键回填只覆盖通话视频和录播视频（`is_video=true` 且 `video_type=1/2`）。这项迁移不改变存储桶权限，也不会产生签名播放 URL。

Fly 部署的 `R2_PUBLIC_DOMAIN` 由现有同名 Fly secret 提供。换资源域名时更新该 secret（可用 `fly secrets set --stage` 与下一次部署一起生效），不要在 `fly.toml` 中重复定义；`MEDIA_PLAYBACK_BASE_URL` 和兼容名单由 `fly.toml` 配置。

上线顺序：先让新域名指向同一批对象，抽查实际视频路径和播放；再部署 API（启动时添加可空列），然后部署管理后台。App 的 `url` 字段仍是完整 URL。当前 App 尚未上架，可以用待上架版本直接验证通话、续播和后台预览；不需要安排旧版 App 回归或迁移旧版客户端的本地进度。验证后备份 `app_medias`、确认所有读写端已升级，然后在具有正确数据库连接配置的 API 环境运行：

```bash
python scripts/backfill_media_object_keys.py           # 仅统计，无写入
python scripts/backfill_media_object_keys.py --apply   # 写入 object_key，清空对应旧 url
```

`unmatched` 是需要人工判断的非托管/不匹配地址，不会被改写。不要在旧版服务仍运行时执行回填；要回退到只读 `url` 的旧版，需先为只存对象键的记录恢复完整 URL。历史通话记录不批量修改；旧记录仍可在接口返回时解析。App 用 `media_id` 记续播，同一条素材之后切换域名不会丢进度。

## 私有 R2 播放试点

只做访问控制：保留现有视频格式，用短期签名 GET 播放，不使用 DRM。未配置 `PRIVATE_PLAYBACK_OBJECT_KEYS` 时不改变任何现有视频。试点无需先回填数据库，也不需要更改公共资源域名或公共桶权限。

1. **准备私有桶。** 在现有 R2 账户中建一个独立的私有桶，不开启 `r2.dev`、不绑定公共域名。选一条 `video_type=1` 通话视频，将原文件复制到私有桶，保留完全相同的原始对象键（例如 `uploads/video.mp4`）和正确的 Content-Type。初期保留公开副本。私有通话视频默认不能用于模拟直播预览。若需保留共用素材的旧行为，在 `PRIVATE_PLAYBACK_LIVE_PREVIEW_MEDIA_IDS` 中显式列出允许的媒体 ID（逗号分隔）；仅已登录的非主播可通过该主播的预览入口取得限时签名。
2. **配置 API 部署环境。** 为私有桶单独创建只读 R2 S3 凭据，通过 Fly secrets 设置 `PRIVATE_PLAYBACK_R2_ACCESS_KEY` 和 `PRIVATE_PLAYBACK_R2_SECRET_KEY`，不要写进 Git。另设 `PRIVATE_PLAYBACK_R2_BUCKET`（私有桶名）、`PRIVATE_PLAYBACK_OBJECT_KEYS`（试点对象键，逗号分隔，精确匹配）。私有桶须与公共 `R2_BUCKET_NAME` 不同，和现有 `R2_ENDPOINT` 属于同一账户及管辖区。可选 `PRIVATE_PLAYBACK_TTL_SECONDS` 默认 `900`（15 分钟，允许 `180`–`3600`）。时长应覆盖素材和缓冲余量。`PRIVATE_PLAYBACK_LONG_OBJECT_KEYS` 可列出较长的素材对象键（逗号分隔，必须同时在签名对象白名单中），这些素材的签名有效期为 2 小时。到期后的新 Range 请求需要新的签名，可重新进入播放。
3. **先验私有播放。** 部署 API 并装上包含签名播放改动的 Android 测试包。在配置完整的 API 环境运行 `python scripts/check_private_playback.py uploads/video.mp4`：必须通过「无签名请求被拒、签名 Range 请求返回 `206`」两项验证。命令不输出签名链接。真机确认签名视频首帧、挂断后续播和扣费表现；接口响应不缓存、签名地址不写数据库，客户端跳过整文件缓存。不要以仍能播放的公开副本作为验收依据。
4. **再关闭单条裸链。** 真机通过后，移除公开桶中该试点视频的副本，清理所有旧 CDN 公共地址的缓存，最后匿名检查旧地址和临时 `r2.dev` 地址都不再返回 `200` 或 `206`。不要删除头像、封面或关闭整个公开桶。若要回滚，先从私有桶恢复公开副本并核对可读，再移除该对象键的签名配置。

签名链接是临时访问凭证：持有者在有效期内仍可下载；结束通话不会立即吊销已发出的链接。现有本地管理后台不会签发私有预览 URL。试点时不要在管理后台替换该视频文件；后台上传的新视频仍走公共桶。

## AI 聊天配置

AI 聊天使用 OpenAI 兼容的 Chat Completions 接口，可接入 OpenAI 或其他兼容服务。
在 `.env` 或部署环境变量中配置：

```dotenv
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_API_KEY=your-api-key
OPENAI_MODEL=gpt-4o-mini
```

- `OPENAI_BASE_URL`：API 根地址，默认 `https://api.openai.com/v1`。请填写服务商提供的根路径（通常包含 `/v1`），不要填写完整的 `/chat/completions` 地址。
- `OPENAI_API_KEY`：服务商的 API Key，生产环境必填。
- `OPENAI_MODEL`：服务商支持的模型 ID，默认 `gpt-4o-mini`。

修改配置后需重启服务。旧的 `GROQ_API_KEY` 不再使用，请迁移到以上配置。
如需继续使用 Groq，可将根地址设为 `https://api.groq.com/openai/v1`，并填写对应的 Key 和模型 ID（如 `openai/gpt-oss-20b`）。
`ENV_MODE=develop` 时仍使用本地随机模拟回复，不会调用 AI 服务，也不需要配置 API Key；验证真实接口时需使用非 `develop` 环境。

## Google 登录配置

在后端运行环境设置 `GOOGLE_OAUTH_CLIENT_IDS`，逗号分隔，只填写实际给 ChatStar App 的 access token 签发所用的 OAuth 客户端 ID，不填客户端密钥。不再使用仓库内写死的 Web 客户端 ID，也不能省略白名单。未配置时 Google 登录返回 `503`，不影响访客、密码或 Google Play 内购。部署前在测试环境用实际包名、签名和 Bundle ID 验证 Google 返回的 `issued_to` 和 `audience` 都属于 ChatStar。

`POST /api/auth/loginGoogle` 接收 `{"access_token":"..."}`。API 调用 Google tokeninfo 核对有效期和客户端归属，再用同一令牌向 Google UserInfo 读取身份；未知客户端或无效令牌返回 `401`，Google 查询异常返回 `503`（若 Google 明确拒绝令牌则为 `401`）。接口不使用客户端提交的用户 ID、邮箱、昵称或头像绑定账号，也不按邮箱自动合并。仅发送 `id_token` 的 App 版本与此接口不兼容，发版前需确认线上客户端使用的请求格式。

## Android 默认账号与登录方式

- 三个登录入口使用 `device-id` 查找本机的默认账号。快速登录只进入本机默认账号；没有默认账号时才注册。密码和 Google 凭证优先确定要登录的已有账号；验证通过后，只有本机未被占用且账号未关联其他设备，或本机已经是该账号的默认设备，才登记或恢复本机绑定。登录其他账号不覆盖本机默认绑定，退出后快速登录仍回到原来的默认账号。
- 新 Google 身份在空设备上可以创建账号；本机已有默认账号时，必须同时提供该账号此前登记的安装凭证才能绑定 Google。原用户 ID、资料、余额和历史不变。如果原账号已绑定另一个 Google 身份，则拒绝覆盖。旧游客首次升级需要先完成一次新版快速登录，再使用 Google 登录绑定；不按邮箱合并任何账号。
- 新 Android App 仅在快速、密码和 Google 登录请求中发送 `X-ChatStar-Device-Credential`。凭证由 App 随机生成，服务器只保存摘要。纯访客（没设密码、没绑 Google）丢失凭证后，只要仍报告原默认设备 ID，新版 App 就能通过快速登录重新登记凭证并进入原账号，不另建账号。这个兜底信任客户端报送的 ID，不是硬件验证。已设置密码或绑定 Google 的账号，仍需要原安装凭证才能快速登录；丢失后只能用原账号的密码、Google 或已有的 Android 恢复凭证登录。
- 部署先升级 API（自动新增 `app_users.login_device_id` 的唯一索引和安装凭证摘要列），再发 Android App。现有 `device_id` 不改写；历史重复设备优先保留旧版快速登录的选择（最早的非 Google 账号，没有则取最早的 Google 账号）。旧版未登记凭证且未设置密码或绑定 Google 的访客继续兼容原设备 ID 登录；已登记凭证的纯访客需要使用新版 App 恢复，旧版访问密码或 Google 账号需使用对应登录方式。
- 经验证的 Google `sub` 写入唯一字段 `google_login_subject`。并发注册不会创建重复身份。历史 `google_id` 重复时保留原记录，拒绝自动绑定，需人工核实归属；不会自动合并账号、余额或资料。

## 商品支付渠道与 PayPal

- Admin → 支付渠道：按包名配置普通钻石、首充和 VIP 的渠道和展示顺序，不读取版本号。未配置沿用 Google Play；清空后暂停新订单，无碍已有订单验单和退款。依次更新 API（自动加列）、后台和 App。
- 在「支付渠道」从 R2 `defaults/channels/` 选择渠道 Logo。`/api/order/channels` 带 `sku`、`type` 时按具体商品返回可用渠道及 `product_type`，第三方只展示有效 USD 商品。VIP 须配置有效天数，为一次性购买，不是自动续订。
- Admin → 商品配置：每个 SKU、商品类型可分别设第三方奖励；未填为 0，不叠加 Google Play 奖励。外部订单锁定价格、钻石、VIP 天数和卡券；确认后发放，全额退款仅回收剩余权益。首充下单和外部扣款前检查资格；已验证扣款的历史订单继续履行。
- `com.example.abtest` 和 `com.chatstar.kekiki` 都可配置。不要让 Sandbox 长期开在正式数据库上：模拟付款也会发放权益。
- **Sandbox：** 在 Sandbox 应用下注册 `https://<API域名>/api/order/paypal/webhook`。API 配置 `PAYPAL_SANDBOX_ENABLED=1`、`PAYPAL_CLIENT_ID`、`PAYPAL_CLIENT_SECRET`、`PAYPAL_MERCHANT_ID`、`PAYPAL_WEBHOOK_ID`、`PAYPAL_RETURN_ORIGIN=https://<API域名>`。使用 Sandbox Personal 买家。
- **Live：** 用已具备正式收款资格的 Business 账户和 Live REST 应用，单独注册 `https://<API域名>/api/order/paypal/live/webhook`。只在后端配置 `PAYPAL_LIVE_CLIENT_ID`、`PAYPAL_LIVE_CLIENT_SECRET`、`PAYPAL_LIVE_MERCHANT_ID`（正式商家的 Merchant ID，不是账号邮箱或 Webhook ID）、`PAYPAL_LIVE_WEBHOOK_ID`、`PAYPAL_LIVE_RETURN_ORIGIN=https://<API域名>`。检查完再设置 `PAYPAL_LIVE_ENABLED=1`；之后可以关掉这个开关暂停新下单，保留 Live 凭证和 Webhook 继续处理已创建订单及退款。不需要修改 `ENV_MODE`，不要把密钥提交到 Git。
- 两个 Webhook 分别订阅 `CHECKOUT.ORDER.APPROVED`、`PAYMENT.CAPTURE.COMPLETED`、`PAYMENT.CAPTURE.PENDING`、`PAYMENT.CAPTURE.DECLINED`、`PAYMENT.CAPTURE.REFUNDED` 和 `PAYMENT.CAPTURE.REVERSED`。客户端通过通用请求头 `X-ChatStar-Payment-Environment: live` 选择正式环境；不带请求头默认 Sandbox，不会回退到另一环境。旧订单迁移为 Sandbox，Live 与 Sandbox 的验签和订单查询互不混用。
- 只有已验签的通知能触发扣款或对账，且仅在完整扣款、金额、币种、收款方和订单一致时发钻。回跳页面不发钻。小额 Live 验收应分别确认正式商家交易入账、ChatStar 发钻和全额退款后的状态；部分退款仍需人工核对。

## Google Play 内购订单绑定

发货前，`/api/order/verify` 会将 Google Play 服务端返回的 `obfuscatedExternalProfileId`
与后台订单的 `transaction_no` 核对；不一致则拒绝发货。当前 Flutter 支付流程会在发起支付时传入此值。

默认也拒绝没有该字段的成功购买。如确需兼容未传该字段的历史购买，可设置
`GOOGLE_PLAY_LEGACY_PROFILE_ID_CUTOFF` 为客户端开始传入该字段的 Unix 时间戳（秒）。
只有后台订单创建时间和 Google 返回的购买时间都严格早于该时间点，才允许按旧流程补单。
没有确认过切换时间时，保持该变量不设置。

### 退款通知与补单

- Play Console 手动退款时，若希望自动回收道具或 VIP，使用同时撤销购买的选项。仅退款的订单可能不会出现在 Google 的作废购买列表里。
- 在 Play Console 发送 RTDN 测试通知，并确认 Fly 日志有 `rtdn.test_received`。后端直连测试不能替代 Pub/Sub 投递检查。
- Google 验单或退款数据提供的订单号保存在 `google_order_id`，后台订单号在数据库中不变。订单历史和退款系统消息优先显示 Google 订单号；没有时才显示后台订单号。消息中的钻石数量为实际扣除数量。重复通知不会重复扣回或保存消息。
- 对于已退款、且确实需要撤销权益但未自动处理的单笔订单，可在具备数据库和 Google Play 凭据的后端环境运行：

  ```bash
  python -m scripts.reconcile_google_refund <后台订单号> --confirm-revoke
  ```

  脚本会向 Google 核对原订单和购买凭据，只处理确认全额退款、且本地仍是已支付的订单。不会再次向 Google 发起退款，也不会开启轮询。

## VIP 快速匹配筛选

新版客户端可在实时匹配和备用播放匹配请求中附带同一个 `match_filters`。API 根据会员有效期校验权限，然后在原有候选资格和计费规则之外叠加年龄、地区、风格条件；没找到时不会放宽条件或扣费。旧客户端不传时保持原行为，无需数据库迁移。发布顺序：先部署 API，再发布新版客户端。

- 年龄取资料中展示的年龄；地区按资料国家归组（兼容国家代码与已有国家名称）。
- 风格取资料里以逗号分隔的完整标签：才艺展示可用 `才艺` / `才艺展示` / `Show` / `Talent Show`；聊天可用 `聊天` / `Chat` / `Chatting`；休闲可用 `休闲` / `Casual`。未设置对应标签的资料只会参与未指定风格的搜索。后台虚拟主播可以在资料的标签栏配置，真人用户可以编辑自己的资料标签。

## 查看日志

应用日志写入标准输出。本地默认是单行文本；Fly 使用单行 JSON。每条日志都有 UTC 日期时间、级别和事件名。HTTP 请求记录路由模板、状态码和耗时，成功的 `/health` 探针不记录。客户端可从响应头读取 `X-Request-ID`，再用它串起同一次请求的验证、业务和错误日志。

- `LOG_FORMAT`：`console`（默认）或 `json`。
- `LOG_LEVEL`：`DEBUG`、`INFO`（默认）、`WARNING`、`ERROR` 或 `CRITICAL`。`DEBUG` 会额外显示资产流水记录等细节。
- 请求日志不包含原始查询参数、请求体、认证头或客户端 IP。支付、聊天和外部服务事件只记录排查需要的元数据；异常日志保留类型和栈帧，不打印原始异常内容。此设置不删除旧日志。
- 实时通话直订阅模式中，`mediaReady` 最多等待 1.5 秒，双端回执验证和首笔结算完成后可以直接返回 `media_open`。超时则继续靠 WebSocket 和状态查询，不改变计费规则。按 `call_id` 对照 `realtime_call.media_receipt`、`realtime_call.setup_phase` 和 `realtime_call.media_receipt_reply`，区分等待双端回执、房间验证、首笔扣费与回执响应。

在仓库根目录（已激活 `.venv`）运行：

```bash
# 只看最近的警告或错误，按北京时间显示
fly logs -a chatstar-api --no-tail --json | python -m scripts.filter_logs --level WARNING --timezone Asia/Shanghai

# 实时跟踪 Google 通知和退款
fly logs -a chatstar-api --json | python -m scripts.filter_logs --event rtdn --event refund

# 查一笔 Google 订单，也支持后台的订单号
fly logs -a chatstar-api --no-tail --json | python -m scripts.filter_logs --order GPA.1234-5678-9012-34567

# 排查验单接口，也可改用 --request-id <响应头中的ID> 查同一次请求
fly logs -a chatstar-api --no-tail --json | python -m scripts.filter_logs --route /api/order/verify

# 排查第三方支付，拿到 App 订单号后可用 --order <订单号> 定位同一笔订单
fly logs -a chatstar-api --no-tail --json | python -m scripts.filter_logs --event order.external

# 对照进程内存与实时通话请求量
fly logs -a chatstar-api --json | python -m scripts.filter_logs --event app.runtime_sample --timezone Asia/Shanghai
```

`--event` 匹配事件名或事件前缀。常用事件：`http.validation_failed`（请求校验失败）、`order.verify.result`（验单结果）、`rtdn.voided_received`（收到作废通知）、`refund.processed`（退款回收已提交）、`refund.skipped`（跳过及原因）。单个业务事件未必包含路由、订单号或请求 ID：这些筛选条件只匹配有该字段的日志，可以先按订单号找到请求 ID，再用请求 ID 查看完整链路。

第三方支付先查 `order.external.created`、`order.external.webhook_received` 和 `order.external.settled`（到账或退款事务已提交）；失败时通过同一个 `request_id` 查看 `order.external.provider_failed` 的 `operation`、`environment`、`provider_status`。没有 `webhook_received` 时，检查商户 Webhook 是否投递到对应环境。日志不包含第三方支付链接、令牌、签名或回调正文。

`app.runtime_sample` 在启动时和之后约每 30 秒输出一条。`rss_bytes` 和 `peak_rss_bytes` 是 Linux 上单个进程当前和历史峰值的驻留内存，不是整个 Fly 虚拟机的内存用量。`rtc_*_count` 是 `window_seconds` 所示窗口内进入实时通话更新处理器的请求数，按 `action` 分组，不代表请求成功，也不记录用户 ID、通话 ID 或请求正文。进程被强制终止时，最后一个未输出的计数窗口可能丢失。

## 日活统计

`daily_user_activity` 按北京时间（`Asia/Shanghai`）记录非主播用户，每位用户每天最多一条。成功登录、通过会话鉴权并完成处理的 HTTP 请求，以及已认证用户建立 WebSocket 连接或发送应用层文本消息，都会记录活跃。连接保持空闲或仅有协议层心跳不算次日活跃。统计写入失败会记录日志，不回滚业务操作。

## 在虚拟环境运行项目

1.进入你的项目文件夹
```bash
cd ~/你的项目文件夹
```

2. 创建名为 .venv 可访问全局包的虚拟环境
```bash
python -m venv .venv --system-site-packages
```

3.激活虚拟环境（Mac zsh）,激活成功后，终端前缀会出现 (venv) 标识。
```bash
source .venv/bin/activate
```

4.在虚拟环境里执行 Python /pip 命令
```bash
python -m pip install -r requirements.txt
```

运行测试（包括使用本地 SQLite 的日活回归测试）：

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q tests
```

5.退出虚拟环境
```bash
deactivate
```

## 自动来电候选

- `/api/user/getAibCandidate` 的真人候选需要当前登录的 WebSocket 在线、主播空闲、未开勿扰，并通过常规实时拨号的身份、拉黑及费用检查。仅可推送但不在线的主播不用于自动来电；用户主动拨号规则不变。
- `call_protocol=3` 在没有候选时返回 `data: null`。客户端只为带 `realtime_ready: true` 的真人候选展示自动来电，不用普通资料补选。先部署 API，再更新 App；不需要数据库迁移。

## 真人主播聊天和送礼

- 真人主播在数据库中标记为 `is_anchor=true`、`is_real=true`。`POST /api/chat/send` 向真人主播发送文本、图片、视频或礼物消息，真人主播用同一接口回复。真人接收方通过 `ws_event_send_chat_message` 接收消息，不生成 AI 回复。
- `POST /api/chat/send` 在保存和投递用户发送的纯文本前，会将 5 位及以上的连续数字、常见电话或手机号码、网址和邮箱地址分别替换为 `***`。发送接口返回脱敏后的文本，图片、视频和礼物数据不受影响。
- 向真人主播购买并赠送礼物时调用 `POST /api/user/sendGift`。该接口会按原规则结算，并自动发送一条 `gift` 消息，无需再调用 `/api/chat/send` 补发。真人聊天消息先落库，离线时可在接收方重连后补发。
- AI 主播保留原有自动回复流程。以真人主播身份发送的 AI 搭讪消息仅通过 WebSocket 即时推送，不写入服务端聊天记录，也不离线补发。用户回复仍正常入库并投递给真人主播，不触发 AI 自动回复。

## 关注与点赞通知

- 只有 AI 主播（`is_anchor=true`、`is_real=false`）会在原有互动场景中随机回关或点赞。真实主播和普通用户不会被代为关注或点赞。
- 真实用户收到新的关注或点赞时，系统会发送一条系统会话消息。在线时通过 WebSocket 推送，离线时在重连后补发。重复操作、取消关注和取消点赞不发送新通知；AI 主播的自动回关和点赞也会通知对应接收者。
- 启动时自动新增 `chat_messages.replay_on_reconnect`。此前未送达的旧系统消息不会被当作新通知补发。

## 新用户首次连接奖励

- 非审核账户首次通过 WebSocket 连接时，按注册时保存的 `device_id` 发放 100 钻石、3 张通话卡、3 张匹配卡和 5 张聊天卡。设备领奖表只保留设备 ID 的摘要，不跟随账户删除；同一个设备 ID 换号或删号重注册不能再领。无有效设备 ID 不发奖。
- 启动时从现存已领取账户回填设备领奖表。上线前已删除且无法找回设备 ID 的历史账户无法回填；如果客户端重装或修改后提交了不同的设备 ID，后端会把它当作新设备。

## 个人资料编辑

- `GET /api/user/profileCountries?locale=es` 返回可选国家或地区（`code`、英文 `name`、本地化 `label`），以及当前资料对应的 `current_code`。
- `POST /api/user/updateInfo` 支持单独提交 `country_code` 或 `language_code`。服务端保存规范国家名称、资料语言代码及名称；不会修改注册 IP 或 App 界面语言。
- 资料语言与 Flutter 的翻译语言选项一致（不含「设备语言」），保留地区和文字变体。翻译列表调整后，从服务端仓库运行 `python scripts/sync_profile_languages.py` 更新允许列表，可用 `--check` 校验同步。

## 用户在线状态

- `online_status`：`0` 在线、`1` 离线、`2` 直播、`3` 忙线、`4` 可通过 Android 推送触达。AI 主播（`is_anchor=true` 且 `is_real=false`）保持原有状态规则。真人主播和普通用户未连接 WebSocket 时，如果服务端已配置推送，且账号有推送令牌和当前登录会话，可标记为 `4`；通话或勿扰仍按忙线处理。Flutter 对 `0` 和 `4` 都显示绿色在线圆点。
- `GET /api/user/getUsers` 的主播列表和普通用户列表均在分页前排序：真实在线且空闲的账号与忙线账号同为最高优先级，其次是可通过推送触达的账号，然后是其他非离线状态，最后是离线账号。同一组内随机排列，原有筛选条件不变。
- 通过 `POST /api/user/updateInfo` 提交 `{"do_not_disturb": true}` 开启 24 小时勿扰，提交 `false` 立即关闭。自己的资料返回 `do_not_disturb_until`（Unix 秒，`0` 表示关闭）。勿扰期间不接收实时通话邀请。
- 真人状态查询和订阅推送使用同一套计算规则。服务端每秒批量检查当前被订阅的账号，首次订阅返回快照，之后只推送发生变化的状态，包含上下线、接通/结束通话、勿扰切换及到期、模拟通话付费时间到期。
- Flutter 在线圆点、直播标签和通话按钮通过共享组件管理订阅，覆盖发现、会话列表、聊天页、用户详情、粉丝、关注、喜欢、黑名单和通话记录。仅在当前路由的可见区域内订阅，列表滑出、切换标签、页面覆盖、进入后台和组件销毁时释放。同一账号在多个可见组件中出现时合并为一项，重连后恢复当前可见集合。
- 订阅保存在当前进程的连接表中，部署继续使用单 worker、单实例。状态变化通常在约 1 秒内推送，客户端可见区域检测有短暂的合并延迟。

### 在线状态订阅协议

在已鉴权的 `/api/ws/connect` 上发送完整可见账号集合，每次发送会替换该连接的上一组订阅。`user_ids` 最多 500 个正整数，空数组清空订阅。服务端自动去重并过滤 AI 主播和不存在的账号，普通用户即使 `is_real=false` 也可订阅。

```json
{"action":"subscribe_presence","data":{"user_ids":[42,44],"subscription_id":1}}
```

服务端使用以下事件返回初始快照和后续增量，`subscription_id` 原样返回。Flutter 每次更新集合及重连都会递增此值，并忽略过期响应。取消订阅会收到空快照，连接断开或登录会话失效时服务端清理该连接的订阅。

```json
{"event":"ws_event_presence","data":{"subscription_id":1,"items":[{"user_id":42,"online_status":0},{"user_id":44,"online_status":3}]}}
```

## 单设备登录

- 每个账号只保留最后一次成功登录的会话。Google、密码和游客登录都会换发 Token；旧 Token 访问受保护的接口返回 HTTP 401，旧 WebSocket 会以 `4409` 关闭，新版 Flutter 退出到登录页，不再重试旧连接。其他后端实例上的空闲旧连接由每 5 秒一次的检查关闭，发送消息前也会核对会话。
- 启动时自动新增 `app_users.login_session_id`。升级前签发的 Token 不含会话 ID，部署后已有客户端需要重新登录一次。登录不会修改注册时的 `device_id`，不影响设备首次奖励；默认设备绑定使用独立字段。

## 登录黑名单

- 游客、Google 和密码登录都读取管理后台的用户、设备、IP 名单。用户 ID、本次请求的 `device-id` 或本次请求的客户端 IP 任一命中黑名单（`status=1`），API 统一返回 HTTP `403`，不创建账户，也不签发或轮换 Token。白名单不能覆盖其他维度的禁用；审核状态继续沿用现有审核逻辑。
- `403` 的 `detail` 返回命中记录的备注；备注为空时返回 `Login is not allowed`。多个维度同时命中时，优先使用设备、其次 IP、最后用户；同一维度有重复记录时取 ID 最大的命中项。备注会直接返回给登录客户端，请勿填写内部信息或个人资料。
- 名单变更在下次登录时生效，不会主动注销已登录的会话。设备名单按 App 报送的设备 ID 匹配，不是硬件级设备验证。
- 默认使用 ASGI 连接的客户端地址。自建反向代理应清理客户端提交的转发头，并只在 ASGI 服务中信任实际代理地址，不要设置 `FORWARDED_ALLOW_IPS=*`。仅当后端请求经过 Fly HTTP 入口时启用 `LOGIN_TRUST_FLY_PROXY=1`：直接访问 Fly 入口时使用 `Fly-Client-IP`，仅当该地址属于 `LOGIN_CLOUDFLARE_NETWORKS` 时读取 `CF-Connecting-IP`。生产域名走 Cloudflare 时需保持 `fly.toml` 中的网段与 Cloudflare 官方网段同步，并在部署后验证真实客户端 IP。

## LiveKit 1:1 video calls (foreground pilot)

- Set `LIVEKIT_URL` (`wss://…`), `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET` on the API service. The client must not receive the secret. Without these variables, the new routes return `503`; legacy call routes are unchanged.
- Run the API and its existing `/api/ws/connect` endpoint in **one worker on one instance** for this pilot. Call membership, ringing timers, and connection leases are in memory, just like the WebSocket connection registry. Do not scale horizontally before moving call state and WS fan-out to shared infrastructure. A process restart ends in-flight sessions rather than restoring them.
- On startup the schema upgrade adds `app_users.is_real`, defaulting to `false` for new and existing accounts. Profile/detail responses and call-record peer data expose the flag. Enable it in the database for selected accounts that can receive LiveKit calls; it is not editable through the public profile endpoint.
- `POST /api/call/realtime` requires `billing_version: 3` and accepts `peer_id` for a direct call, or `mode: "match"` without a `peer_id`. A paid call pairs one ordinary user with one real anchor. Random matching tries eligible WebSocket-connected peers first, skipping anyone in do-not-disturb, blocked, or already in a real-time call. An ordinary user's match can fall back to an AI anchor's video through `POST /api/call/prepare` when real-time matching returns `no_match`. An anchor's match also skips users in paid simulated calls and requires a call card or enough diamonds to cover the anchor's `call_price`. If no eligible online user can be reached, the anchor's match can send an Android FCM invitation to an eligible offline user with a registered push token and active login session. `no_match` means no invitation was delivered. `ws_event_realtime_call` never carries LiveKit credentials.
- `POST /api/call/realtime/{call_id}` accepts `status`, `accept`, `join`, `warmup`, `mediaReady`, `paymentApplied`, or `end`. Both routes require authorization and `X-ChatStar-Call-Client` (an app-session UUID). With `REALTIME_CALL_WARMUP=1` (off by default), only the originating device can request a one-time, 12-second, publish-only room token while ringing. The app preconnects without capturing audio or video. The selected recipient gets its token only on acceptance. Only the two selected devices can confirm media. Ringing expires after 30 seconds. Both devices must refresh their leases; a missed 40-second heartbeat ends the call.
- Inviting and accepting do not charge. When both selected devices indicate `media_receipts: true` (on invitation and acceptance respectively), only the two accepted devices receive subscribe-enabled room tokens. They can receive tracks immediately, without a `ListParticipants` readiness poll or `UpdateParticipant` on the media startup path. Before the first debit, both devices must report an actual decoded video frame and audio RTP via `mediaReady` with `media_receipt` (`local_sid`, `peer_sid`, `video_sid`, `audio_sid`). The API checks that both reports refer to the active, subscribe-enabled participants and current unmuted camera/mic publications in this room. A missing, stale or mismatched receipt cannot open billing. Confirmation remains client-reported, not independent proof of playback. The API can retry subscribing an unconfirmed device in the background; that retry does not gate either receipt.
- Subscribe-enabled join responses include a room-scoped `retry_token` for the second attempt. The retry uses a separate LiveKit identity, so a late initial handshake cannot displace it. Direct media setup has 35 seconds from acceptance, including both media receipts and room verification. Accepted responses report the time left as `media_setup_remaining_ms` while setup is pending; the app caps joins and retries to leave time for publication and confirmation. Billing follows only the participant identities and track SIDs verified against the two devices' receipts.
- `REALTIME_CALL_SUBSCRIBE_ON_ACCEPT=0` rolls new calls back to the legacy v3 path. Mixed client versions, and calls with an already-issued warmup token, also use that path: publish-only tokens, server-side permission updates after both sides publish, and the existing dual-device media confirmation. Warmup is not issued to capable callers while subscribe-on-accept is enabled.
- `REALTIME_CALL_PERMISSION_FIRST=1` is a default-off experiment: grant both subscription permissions, then explicitly subscribe only devices that haven't confirmed media after two seconds. This does not change billing verification or paid-period reconnect handling. `realtime_call.room_rpc` logs each mutation attempt without credentials or media payloads. `realtime_call.setup_track_checks` aggregates publication polling per call and records the last observed caller/callee track states even if setup is canceled; individual polls are logged at DEBUG.
- The ordinary user pays regardless of who initiates. The anchor's `call_price` is truncated to whole diamonds and locked for the call. The first 60 seconds of a direct call, including a call started through anchor-initiated random matching, cost the ordinary user one call card or `call_price` diamonds. A managed host's earning is recorded in USD, not credited to the diamond wallet. The first 20 seconds of a match initiated by an ordinary user cost one match card or 400 diamonds. Call-card (up to 60s) and match-card (up to 20s) segments earn at the normal call price for active settlement hosts, prorated to complete ten-second intervals after acknowledgement. The 400-diamond match entry does not earn host income. Later confirmed segments use the frozen diamond price and the settlement terms recorded for the segment. See [the settlement formulas](docs/reward-economics-plan.md#一最终分配口径). Debits and credits commit together. The paying device must send `paymentApplied` with the current `billing_period` within 10 seconds of the server publishing it; the receipt is recorded durably and is idempotent. Hangup, timeout, or server recovery reverses only an unacknowledged segment, including the first segment. The server closes the room when renewal fails.
- At a renewal boundary, the API allows up to 8 seconds for missing participants, subscriptions, or publications to recover. It repairs missing subscription permissions when both sides have published, then rechecks RoomService before charging. It does not charge a new segment while waiting for verification; muted tracks still count as published. `realtime_call.renewal_check` records recovered or failed checks with the billing period and room state, without room credentials.
- Card income is applied by the API and does not depend on the client capability flag. In-flight calls retain their original billing decision. Verify media and both wallets with two devices and one account per role in an isolated test environment. The test entry bills normally. For Android background invitations, see the FCM configuration below.

## 模拟通话：开始播放后计费

- 新版客户端用 `POST /api/call/prepare` 选预录视频、校验余额并锁定报价，不扣费。待开通记录两分钟内有效，未开通不出现在通话历史。
- 通话页确认播放进度实际前进后请求 `POST /api/call/start`。同一通话重复请求不重复扣。普通视频首段 60 秒：扣一张通话卡或 `call_price` 钻石，两种情况下 AI 主播均收到 `call_price` 钻石，真人主播不获得钱包钻石。匹配首段 20 秒：扣一张匹配卡或 400 钻石，主播不分成。
- 后续 `/api/call/renew` 携带当前 `billing_period`，由服务端校验到期后按锁定的整数 `call_price` 结算下一个 60 秒计费段。客户端在到期时检查实际播放进度，连续 10 秒没有进度则挂断。普通用户扣费与 AI 主播等额入账同一事务提交；触发退款时只冲正实际发放过的主播收益。
- 先部署 API，再发新版 App。旧版非直播 `/api/call/create` 仍在创建时扣费，但使用同一套身份和收益规则；旧版续费不改请求格式，服务端按锁定价格和已付周期去重。直播维持原行为。播放信号来自客户端，不是 CDN 层的播放证明。

## 主播公开招募与 USD 月结

1. 先部署本 API，启动会建 `host_settlement_config`、`host_applications`、`host_earnings`、`host_payouts`、`host_agreements`、`host_agreement_acceptances`，并升级 `realtime_call_billing` 和 `app_calls`。Admin 和 API 必须使用同一数据库，再部署 Admin 和 Flutter。上线或测试前不要使用生产 PayPal 账户自动发款；本功能不会调用 PayPal、不处理银行卡或密码。
2. 新版个人主播通过官网合作页的邮箱联系；运营在 Admin「主播入驻与结算 → 入驻记录」按现有用户 ID 录入。初审通过后，运营在「用户与主播 → 网页签约」生成一次性链接并手动发送；申请人在手机或电脑网页签署并确认本人合规提现方式，后台核验年龄、身份及收款账户后开通。结算费率和有效协议仍需预先配置。「接收旧版 App 内申请」仅控制旧版自助提交，关闭后不影响历史申请、邮件录入和结算。暂停不改变真人角色，但拦截新的实时通话和礼物，并停止下一段实时通话计费。
3. 有效真人通话按服务端实际钻石扣款和通话分成比例记账。通话卡（最多 60 秒）和匹配卡（最多 20 秒）的首段由平台承担，已开通结算的主播按原通话价格和已确认有效通话时长计入收益，每满 10 秒计算，无需后台开关或新版客户端。用 400 钻进入匹配的首段和未确认计费段不入账。礼物按实际钻石成交价和礼物分成比例记账。常规期两项比例在 Admin「主播入驻与结算 → 主播分成比例」独立配置，目标为 60%；主播开通后的 90 天招募期目标为 70%。公会主播本人不低于同期个人主播，公会 10% 从平台份额中承担。通话段和礼物在扣费时各自保存比例和钻石折算率，已记录的计费段（包括待确认段）、礼物和账单不追溯。免费钻石用于符合条件的真人通话或礼物均可产生分成；真人主播只通过符合条件的项目获得美元分成；聊天和其他未计入分成的消费不产生主播收入。新通话、聊天和礼物不再给真人主播发放钱包钻石，历史流水和余额不追溯。单笔精确到百万分之一 USD，账单截到美分，余数滚入下期。
4. 月结任务随 API 运行：北京时间月初自动结算上月，启动时补算最近已结束账期；若停机跨过多个账期，未出账收入并入最近一次账单。扣手续费前累计至少 $10 才出账，预计每月 10 日前付，未过门槛的余额结转。你按账单在 PayPal 手动发 USD 全额，并按实际支付结果登记交易号；如 PayPal 已从主播收款扣费，不要在发款时再减一次。记录实际收款费后，App 可展示净到账；渠道未确认可用前不要勾选开通。
5. 实时通话的未确认扣款退款不会产生收入。可定位到已确认原消费的全额退款，可以在后台追加分成冲正，下期抵扣；不覆盖原账单，也不把普通充值退款自动归到某笔通话或礼物。免费钻石可以产生真实应付，试运营前须核算赠送额度和预计成本。
6. 退出结算：先升级 API（自动迁移结算表），再升级 Admin 和 App。主播可以在收入页申请结束合作，管理员也可在申请列表停止新接单；新付费通话和礼物立即停止，已打开的通话仍可按原规则结算。待通话结束、收入和退款核对完成后，在 Admin 确认最终结算。只对尚未出账的余额生成一张退出结算单，不设 $10 门槛；已出账的待付和失败账单继续按原单处理。截止日为退出申请次月 10 日（UTC+8）。普通账号和收入页仍可用。余额低于 1 美分或结算后发现需要补做退款冲正时转人工核对，不修改旧账单；手续费可能吃掉余额或收款异常时先联系主播，并保留应付款、标记「待处理」。

### 1.0.3+21：同账号转为主播

- 新注册（游客、Google）均为普通用户。个人主播审批开通或公会首次开通时，在原账号上启用真人主播身份，不另建账号；用户 ID、登录会话、资料、余额和业务记录不变。旧版初审申请仍可完成签约及开通，也使用原账号。未结束的实时通话结束后才可开通。
- 新版 App 不提供身份切换，旧版调用 `POST /api/auth/switchIdentity` 返回 `410`。开通通知发给原用户 ID；App 收到系统消息、恢复前台或刷新资料时可读取新的角色与收益权限。
- 历史已经拆分的账号不自动合并。密码登录时可直接输入原主播号和已有密码，登录后仍显示原主播号；密码和设备绑定仍由关联的原登录账号管理。既有资料、钱包和账单各自保留。历史绑定字段继续用于查询和结算，但新开通不写入。
- 依次部署 API、Admin、Flutter，无需为此功能新建数据库列。验收时使用同一账号走一遍注册、申请、审核开通和登录，确认应用仍使用原用户 ID。

### 在后台发布主播合作协议

- 首次上线先部署 API 完成数据库迁移，再部署 Admin、官网和新版 App。官网 `/host-agreement/` 跳转到 API 的公开协议页；App 与公开网页读取同一份已发布正文。以后发新版不需要重新部署或运行脚本。
- 在 Admin「主播入驻与结算 → 编辑与发布协议」填写纯文本、点击「保存草稿并预览」，再点「发布此草稿」。草稿不对外；发布时自动生成 `host-v1`、`host-v2` 等版本并保留旧版协议和旧签署记录。不修改招募开关、分成、申请状态或账单。
- 当前版本用于首次开通校验，历史同意记录永久保留用于审计。待审的一步申请遇到换版时，需撤回后按新版重新提交；已经初审的旧流程申请人需确认新版和 PayPal。已开通或暂停的主播不会因此补签或停权。

### Android FCM

为当前 API 环境配置 `FCM_PROJECT_ID`，并在该 Firebase 项目启用 Firebase Cloud Messaging API。后端使用 Google Application Default Credentials，也支持以部署 secret 注入 `FCM_SERVICE_ACCOUNT_JSON`。凭据需要在目标 Firebase 项目具备 `cloudmessaging.messages.create` 权限。Android 对应 flavor 的 Firebase 配置需要属于同一目标项目。

聊天消息提交后优先经 WebSocket 发送。WebSocket 未送达时，服务端通过 FCM 发送通知。消息保留为待同步，客户端重连后补收。实时通话的 FCM 回退适用于一对一呼叫和真人主播发起的随机匹配。主播优先匹配在线且可接听的普通用户，再尝试向符合接听条件的离线用户推送来电。普通用户发起的匹配不推送离线主播，无可接通的在线真人主播时回退 AI 主播。来电点击后由信令服务确认状态。关闭功能时移除 `FCM_PROJECT_ID`。

Android 聊天 FCM 通知会自动附带可用的预览，无需额外配置。FCM 数据可包含发送者昵称和最多 120 字符的消息摘要；图片、视频、礼物的预览正文只显示类型，不包含媒体地址或礼物明细。旧版 App 或未携带预览的通知仍显示通用提示。先发布对应的隐私政策，再部署服务端和支持预览的 Android 包。

正式预约开始前 5 分钟，服务端会通过同一 FCM 配置向预约主播发送一次独立的 Android 系统提醒（需新版 App、有效登录会话及通知权限）。已取消、非正式预约或已开始的预约不会触发；不补发到点通知，也不写入聊天或签到。通知点击打开对应预约详情，不参与结算。

### 主播通话价格

「编辑资料 → 通话价格」仅主播身份可用。`POST /api/user/updateInfo` 的可选 `call_price` 字段仅接受 1000–100000 的整数（钻石/分钟），只更新当前主播账号的 `app_users.call_price`。未提交该字段的旧版资料更新不会修改价格。新通话以发起时报价为准，已有锁定报价的通话不重算；旧直播门票仍按通话单价的 3 倍报价，已保存的门票报价保持不变。

### 个人资料兴趣标签

Flutter 的「编辑资料 → 兴趣标签」使用 `POST /api/user/updateInfo`，每次提交 `add_tag` 或 `remove_tag` 之一，只修改当前账号。最多添加 20 个标签，每个不超过 32 个字符，不能含逗号，同一标签不区分大小写去重。标签仍以逗号分隔的字符串保存在 `app_users.tags`，个人资料和预览继续使用 `tags` 字段，无需数据库迁移。上线时先部署 API，再发布新版 App。

### 个人资料相册

Flutter 的「编辑资料 → 相册」读写 `app_medias` 中的普通素材。`album_position` 由 API/后台在启动时自动补齐；尚未排序的历史素材按 ID 放在已排序内容之后。通话和直播素材不受相册排序影响。

- 公开上传复用现有公共 R2 桶；新上传的 VIP 照片、视频存入 `PRIVATE_PLAYBACK_R2_BUCKET`，详情只向 VIP 签发限时读链接。本人可从编辑相册查看自己的内容；资料预览固定为非 VIP 访客视角。
- 在 API 的部署环境中通过 secrets 设置 `PROFILE_ALBUM_R2_ACCESS_KEY` 和 `PROFILE_ALBUM_R2_SECRET_KEY`，使用仅授权给该私有桶的写入凭据。读签名仍使用现有只读的 `PRIVATE_PLAYBACK_R2_*` 配置。后台用于预览的 `PRIVATE_UPLOAD_R2_*` 应指向同一个桶。私有上传配置缺失时 VIP 上传失败，不会回退到公开桶。
- API 接收 JPEG 照片（最多 10 MiB）和 MP4/MOV 视频（最多 50 MiB）；部署代理需要允许相应大小的 multipart 请求。新视频没有封面时显示视频占位卡。旧 VIP 素材若曾存在于公开桶，API 不再向非 VIP 返回链接或封面，但已公开的旧文件不会自动迁移或撤销访问。

### 账号注销与媒体清理

- App 和网页的注销接口共用事务：删除普通账号及绑定的主播资料、媒体行、关注/点赞/拉黑关系、日活明细和原有的聊天、通话、任务、举报及恢复凭据，更新仍在使用的社交计数。订单、账本、退款、主播收益结算和防重复奖励凭据等保留。
- API 启动时创建 `user_uploads`。上传时登记 R2 对象归属，注销时把对应记录变为待删除任务；后台只在事务提交后删除对象。任务失败会退避重试，重启或多实例不会丢失任务。已经签发的 PUT 不能单独撤销，清理会等上传链接失效并留出传输缓冲。
- 公开桶使用现有 `R2_*` 凭据，私有桶使用 `PROFILE_ALBUM_R2_*` 上传凭据；两套凭据都需要对相应桶有删除权限。上线后用测试账号确认两桶均可清除，并检查 `user_uploads` 中 `owner_account_id IS NULL` 的任务及 `attempts` 是否持续积压。更换桶前应处理旧桶的待删除任务。
- 已有相册仅对仍有记录、且匹配服务端生成的 `profile-album/<用户ID>/<UUID>.<后缀>` 文件做归属补录。无法验证归属的老头像、先前已丢失记录的老相册、默认素材和第三方文件不自动删除。R2 对象删除不等同于清除 CDN 缓存、服务商副本或备份。隐私说明应在新 API 上线后同步发布。
