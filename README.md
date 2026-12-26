# OptikLink-M

> OptikLink 面板的自动签到 + 服务器保活，跑在 GitHub Actions 上，躺平不用管。

## 它做什么

每 3 天一次（`cron: '0 1 */3 * *'`，UTC 01:00），这个 workflow 自动：

1. **通过 Discord OAuth 登录 OptikLink 面板** — 用你的 Discord 令牌完成授权
2. **过 Cloudflare Turnstile 验证** — OptikLink 新增的 Quick Verification 步骤（随机数学题 + Turnstile 复选框），用真实有头浏览器过掉
3. **签到确认** — 检查 Dashboard 页面，提取登录状态、用户名、到期时间
4. **服务器保活** — 面板服务器（Pterodactyl）处于离线状态时自动发送启动指令
5. **推送报告** — 登录结果通过 Telegram Bot 推送给你
6. **自动更新 Client ID** — 如果 OptikLink 更换了 Discord OAuth 的 `client_id`，脚本会自动探测并更新 GitHub Secret（省得你手动改）

## 文件结构

| 文件 | 用途 |
|---|---|
| `optiklink_login.py` | 主脚本：登录、过 Turnstile、签到、服务器保活、TG 推送 |
| `generate_xray_config.py` | 从 VLESS 链接生成 Xray 客户端配置（用于代理出口） |
| `test_discord.py` | 调试工具：测试 Discord API 授权参数是否有效 |
| `time.txt` | 每次运行自动更新时间戳，保持仓库活跃 |
| `.github/workflows/main.yml` | GitHub Actions 工作流定义 |

## 部署

### 1. Fork 这个仓库

点右上角 Fork。

**Fork 之后必须手动启用 Actions**：GitHub 默认在 fork 里禁用 workflow（`/actions/workflows` 返回空、Actions 页显示 "Workflows aren't being run on this forked repository"）。
打开 fork 的 Actions 页 → 点 "I understand my workflows, go ahead and enable them" → 点进 `OptikLink 每日自动登录+服务器保活` → Enable workflow。不点这一步 cron 永远不会跑，也不会报错。

> 另外：上游仓库的 Secrets 不会跟着 fork 复制，下面的 Secrets 必须在自己的 fork 里重新配一遍。

### 2. 配置 Secrets

去 Settings → Secrets and variables → Actions → New repository secret，添加以下内容：

| Secret | 说明 |
|---|---|
| `DISCORD_TOKEN` | 你的 Discord 用户令牌（`Authorization` header 值，`mfa.xxx` 格式） |
| `BOT_TOKEN` | Telegram Bot Token（从 [@BotFather](https://t.me/BotFather) 获取） |
| `CHAT_ID` | 接收推送的 Telegram 用户/群组 ID |
| `VLESS_NODE` | VLESS 链接，用于 Xray 代理出口（绕过 OptikLink 的 IP/地区限制） |
| `PANEL_API_KEY` | （可选）Pterodactyl 面板 API Key，用于服务器保活 |
| `PANEL_SERVER_ID` | （可选）指定服务器 ID，不填则自动取第一个 |
| `EXPIRE_DATE` | （可选）手动指定到期日期作为后备 |
| `DISCORD_CLIENT_ID` | （可选）Discord OAuth client_id，脚本会尝试自动探测 |
| `DISCORD_REDIRECT_URI` | （可选）Discord OAuth 回调地址 |

### 3. 启动 Workflow

- 默认每 3 天运行一次（`cron: '0 1 */3 * *'`）
- 也可以手动触发：Actions → OptikLink 每日自动登录+服务器保活 → Run workflow

## 依赖

全部由 workflow 自动安装，本地不用装：

- Python 3.12+
- `requests` / `cloudscraper` — 第一阶段的 HTTP 登录
- `seleniumbase` — 第二阶段浏览器过 Turnstile（UC 模式，内含 undetected-chromedriver）
- `xvfb` + Chrome 运行库（`libnss3` `libdrm2` `libxkbcommon0` `libgbm1` `libasound2t64` 等）— 给有头 Chrome 一个虚拟显示
- `xray` — VLESS 代理出口（workflow 里现下载二进制）

## 已知问题

- **Turnstile 令牌偶发拿不到，脚本会自动重试。** Cloudflare 的风险评分每次不同，偶发可能不放行。令牌没生成时脚本会再次点击 Turnstile 并等待，重复几次后才失败；连重试都用完仍失败才会让该次运行失败，等 cron 下次补。
- **`自动更新 DISCORD_CLIENT_ID Secret` 这一步大概率 403。** 默认的 `GITHUB_TOKEN` 没有写仓库 secret 的权限，已加 `continue-on-error` 不会拖垮运行；真碰到 client_id 变更时按日志提示去 Settings 手动改 Secret。
- **关于 `DISCORD_TOKEN` 被吊销（其他项目一起 401）。** 原因不是 OptikLink 消耗 token，而是 Discord 反滥用：同一个用户 token 从陌生代理/VPN IP 调用 `/oauth2/authorize`，且带不一致的客户端指纹时，会被判定疑似盗号并吊销 token。脚本里 Discord 授权请求**默认直连（不走 VLESS 代理）**，并发送与 UA 匹配的完整 `X-Super-Properties`；浏览器访问 OptikLink 面板仍走代理（不影响过 VPN 检测）。如果你那边直连也不行、手上有一个其他项目也在用的固定代理，可以在仓库 Variables 里设 `DISCORD_PROXY` 指定 Discord API 的出口。
- **不配 `BOT_TOKEN` / `CHAT_ID` 也能跑**，只是不推 Telegram（脚本会打一行「跳过推送」）。
- **面板规则（抓包确认）**：到期日（页面上的 `SERVICE EXPIRE`）每次登录 Dashboard 会往后延，官方说 7 天内登录一次即可；超过 3 天不登录，系统会直接关掉你的服务器（所以 cron 设的是 3 天一次）。另外页面写着**退出他们的 Discord 服务器所有服务器会被删**，别退群。

## 免责声明

这个项目仅供学习和个人自动化使用。使用 Discord 用户令牌进行 OAuth 授权可能违反 Discord 服务条款，请自行评估风险。
