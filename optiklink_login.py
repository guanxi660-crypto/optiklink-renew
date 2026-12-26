#!/usr/bin/env python3
"""
OptikLink 自动登录脚本 v4.4
- 修复空 secret 覆盖默认值（workflow 里 secret 未设置时 env 是空串，
  os.environ.get(k, default) 拿到的是 ""，不是 default）
- 修复数学题取值（页面首个 <strong> 不一定是算式）与运算优先级
- 增加 /error/vpn 检测
- 增加 Quick Verification 处理（SeleniumBase UC 模式浏览器过 Turnstile）
- 保持原始 Dashboard 判断逻辑不变
- 到期时间自动从页面提取
"""

import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse, urljoin, parse_qs, urlencode

import requests as _req  # 始终可用，cloudscraper 依赖它

# 优先使用 cloudscraper 绕过 Cloudflare
try:
    import cloudscraper
    USE_CLOUDSCRAPER = True
    print("[信息] 使用 cloudscraper 绕过 Cloudflare 人机验证")
except ImportError:
    USE_CLOUDSCRAPER = False
    print("[警告] cloudscraper 未安装，将使用普通 requests，可能无法绕过 Cloudflare")

# ─────────────────────────────────────────────────────────────
# 配置（环境变量）
# ─────────────────────────────────────────────────────────────
DISCORD_TOKEN       = os.environ.get("DISCORD_TOKEN", "")
TG_BOT_TOKEN        = os.environ.get("BOT_TOKEN", "")
TG_CHAT_ID          = os.environ.get("CHAT_ID", "")
EXPIRE_DATE_RAW     = os.environ.get("EXPIRE_DATE", "")
PANEL_API_KEY       = os.environ.get("PANEL_API_KEY", "")
PANEL_SERVER_ID     = os.environ.get("PANEL_SERVER_ID", "")
SERVER_START_WAIT   = int(os.environ.get("SERVER_START_WAIT") or "60")
PROXY_URL           = os.environ.get("PROXY_URL", "")

# Discord API 专用出口：默认直连（不走 VLESS 代理）。
# Discord 反滥用对「用户 token 从陌生代理/VPN IP 调用」很敏感，一旦判定疑似盗号
# 会把 token 吊销（所有项目一起 401）。需要固定住宅 IP 时再设 DISCORD_PROXY。
DISCORD_PROXY         = os.environ.get("DISCORD_PROXY", "")

# 硬编码后备参数（从成功的登录链接中提取）
FALLBACK_CLIENT_ID = "933437142254887052"
FALLBACK_REDIRECT_URI = "https://optiklink.com/login"
FALLBACK_SCOPE = "guilds guilds.join identify email"

# workflow 里 `DISCORD_CLIENT_ID: ${{ secrets.X }}` 在 secret 未设置时注入的是空
# 字符串，second arg 的默认值根本不会生效 —— 所以这两项必须用 or 兜底。
DISCORD_CLIENT_ID    = os.environ.get("DISCORD_CLIENT_ID") or FALLBACK_CLIENT_ID
DISCORD_REDIRECT_URI = os.environ.get("DISCORD_REDIRECT_URI") or FALLBACK_REDIRECT_URI
PANEL_URL            = os.environ.get("PANEL_URL") or "https://control.optiklink.net"

HEADERS_BROWSER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# 真实格式的 X-Super-Properties（base64 JSON）。原来写死 "eyJvcy...lIn0=" 是残缺
# base64，配 Chrome UA 一起发给 /oauth2/authorize 属于明显的自机器人指纹，容易被风控。
DISCORD_SUPER_PROPERTIES = base64.b64encode(json.dumps({
    "os": "Windows",
    "browser": "Chrome",
    "device": "",
    "system_locale": "en-US",
    "browser_user_agent": HEADERS_BROWSER["User-Agent"],
    "browser_version": "131.0.0.0",
    "os_version": "10",
    "referrer": "",
    "referring_domain": "",
    "referrer_current": "https://discord.com/",
    "referring_domain_current": "discord.com",
    "release_channel": "stable",
    "client_build_number": 335000,
    "client_event_source": None,
}, separators=(",", ":")).encode()).decode()

# ─────────────────────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────────────────────
def mask(value: str, keep: int = 4) -> str:
    if not value:
        return "***"
    if len(value) <= keep * 2:
        return "***"
    return value[:keep] + "***" + value[-keep:]

def mask_url(url: str) -> str:
    return re.sub(r'(code|token|access_token|refresh_token)=[^&]+', r'\1=***', url)

def create_session():
    """创建带有代理和浏览器头部的会话"""
    if USE_CLOUDSCRAPER:
        sess = cloudscraper.create_scraper()
    else:
        sess = _req.Session()
    if PROXY_URL:
        sess.proxies = {"http": PROXY_URL, "https": PROXY_URL}
        print(f"[信息] 使用代理: {PROXY_URL}")
    else:
        print("[信息] 直连（无代理）")
    sess.headers.update(HEADERS_BROWSER)
    return sess

_tg_session = None

def tg_send(title: str, content: str):
    """发送 Telegram 消息（Markdown），带自动重试（3次）。
    Markdown 解析失败（用户名/错误信息里带 _ * ` 之类）时退回纯文本再发一次。
    """
    global _tg_session
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("[Telegram] 未配置 BOT_TOKEN / CHAT_ID，跳过推送")
        return
    if _tg_session is None:
        _tg_session = _req.Session()
        _tg_session.headers.update({"Content-Type": "application/json"})

    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    plain = f"{title}\n\n{content}"
    text = f"*{title}*\n\n{content}"
    payload = {"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "Markdown", "disable_web_page_preview": True}

    for attempt in range(3):
        try:
            resp = _tg_session.post(url, json=payload, timeout=15)
            result = resp.json()
            if result.get("ok"):
                print(f"[Telegram] 推送成功 | chat_id={mask(TG_CHAT_ID)}")
                return
            desc = result.get("description", "unknown")
            print(f"[Telegram] 推送失败: {desc}")
            # Markdown 解析被拒时退回纯文本，报告不能因为格式问题丢掉
            if "parse" in desc.lower() or "entities" in desc.lower():
                plain_payload = {k: v for k, v in payload.items() if k != "parse_mode"}
                plain_payload["text"] = plain
                fb = _tg_session.post(url, json=plain_payload, timeout=15)
                if fb.json().get("ok"):
                    print("[Telegram] 纯文本兜底推送成功")
                else:
                    print(f"[Telegram] 纯文本兜底也失败: {fb.json().get('description', 'unknown')}")
                return
        except Exception as e:
            print(f"[Telegram] 请求异常 (第{attempt+1}次): {e}")
        if attempt < 2:
            time.sleep(2)
    print("[Telegram] 推送最终失败（重试耗尽）")

# ─────────────────────────────────────────────────────────────
# 登录核心流程
# ─────────────────────────────────────────────────────────────
def discover_oauth_params(session):
    """从真实登录入口探测 OAuth 参数。
    HAR 证据：/auth 是静态营销页，里面只有 discord.gg 邀请链接，没有 oauth2 授权 URL
    （原来在这里正则扫页面，永远扫不到）。真正的链路是跟着 /login 的 302 走：
      GET /login → 302 login?action=login
                 → 302 https://discordapp.com/api/oauth2/authorize?scope=...&client_id=...&redirect_uri=...
    参数就在 Discord 那一跳的 Location 里。
    """
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": FALLBACK_SCOPE,
    }
    print("[A] 探测 OAuth 参数...")
    found = False
    url = "https://optiklink.net/login"
    for hop in range(5):
        r = session.get(url, timeout=15, headers=HEADERS_BROWSER, allow_redirects=False)
        loc = r.headers.get("Location") or ""
        print(f"    hop{hop}: {r.status_code} {mask_url(url)} → {mask_url(loc[:120])}")
        if not loc:
            break
        if "discord" in loc and "oauth2/authorize" in loc:
            qs = parse_qs(urlparse(loc).query)
            for k in ("client_id", "redirect_uri", "scope", "state"):
                if qs.get(k):
                    params[k] = qs[k][0]
            found = True
            break
        url = urljoin(url, loc)
        if "discord.com" in url or "discordapp.com" in url:
            break          # 已经到 Discord 自己页面，不跟了
    if not found:
        print("    跳转链路里没拿到 Discord 授权 URL，改用已配置/内置参数")
    if params["client_id"] != DISCORD_CLIENT_ID:
        new_cid = params["client_id"]
        print(f"    client_id 变更: {mask(DISCORD_CLIENT_ID)} → {mask(new_cid)}")
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with open(github_output, "a") as f:
                f.write(f"new_client_id={new_cid}\n")
    return params

def create_discord_session():
    """Discord API 专用 session：默认不走 VLESS 代理，减少陌生 IP 触发 token 吊销。"""
    sess = _req.Session()
    sess.trust_env = False
    if DISCORD_PROXY:
        sess.proxies = {"http": DISCORD_PROXY, "https": DISCORD_PROXY}
        print(f"[信息] Discord API 走指定代理: {DISCORD_PROXY}")
    else:
        print("[信息] Discord API 直连（不走代理，避免风控吊销 token）")
    return sess

def discord_authorize(session, oauth_params):
    """Discord授权 - 使用独立直连 session + 合法指纹，降低 token 被风控吊销概率"""
    print("[B] Discord 授权...")

    client_id = oauth_params.get("client_id") or FALLBACK_CLIENT_ID
    redirect_uri = oauth_params.get("redirect_uri") or FALLBACK_REDIRECT_URI
    scope = oauth_params.get("scope") or FALLBACK_SCOPE

    if oauth_params.get("client_id"):
        print(f"    [来源: 已配置 / 自动探测]")
    else:
        print(f"    [来源: 硬编码后备]")
    print(f"    client_id: {mask(client_id)}")
    print(f"    redirect_uri: {redirect_uri}")

    post_params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
    }
    if "state" in oauth_params:
        post_params["state"] = oauth_params["state"]

    headers = {
        "Authorization": DISCORD_TOKEN,
        "Content-Type": "application/json",
        "User-Agent": HEADERS_BROWSER["User-Agent"],
        "Referer": "https://discord.com/oauth2/authorize?" + urlencode(post_params),
        "Origin": "https://discord.com",
        "X-Super-Properties": DISCORD_SUPER_PROPERTIES,
    }

    dsess = create_discord_session()
    # 不填伪造的 location_context guild_id=10000（非本用户服务器会额外触发校验异常）
    r = dsess.post("https://discord.com/api/v10/oauth2/authorize",
                   params=post_params,
                   json={"authorize": True, "permissions": "0"},
                   headers=headers, timeout=15, allow_redirects=False)
    print(f"    Discord 状态: {r.status_code}")

    if r.status_code == 200:
        try:
            data = r.json()
            if "location" in data:
                return data["location"]
        except Exception:
            pass

    if r.status_code in (301,302,303,307,308) and "Location" in r.headers:
        return r.headers["Location"]

    # 把 Discord 的报错原文带出来，不然 400/401 只能猜
    raise RuntimeError(f"Discord 授权失败 HTTP {r.status_code}: {(r.text or '')[:200]}")

# ─────────────────────────────────────────────────────────────
# 浏览器登录 + Quick Verification
# ─────────────────────────────────────────────────────────────
# /login?code= 现在会先返回 Quick Verification 页面：随机数学题 + 真实
# Cloudflare Turnstile（managed 模式，服务端校验 cf-turnstile-response）。
# 纯 HTTP 造不出令牌；无头浏览器也会被拦（自动化指纹，实测令牌始终为空）。
# 必须真实有头浏览器 + OS 级鼠标点击，所以这一步用 SeleniumBase UC 模式。
# math_answer 和 cf-turnstile-response 都正确才会放行。
# 算式是多操作数链（实测 "2 + 2 + 1"），只取前两个数会把答案算错
VERIFY_STRONG_RE = re.compile(r'<strong[^>]*>([^<]*)</strong>', re.I)
VERIFY_TEXT_RE = re.compile(r'What\s+is\s+([0-9+\-×*/÷%\s]+?)\s*\?', re.I)
MATH_TOKEN_RE = re.compile(r'\d+|[+\-×*/÷%]')
MATH_EXPR_RE = re.compile(r'^\d+(?:\s*[+\-×*/÷%]\s*\d+)+$')
TURNSTILE_TOKEN_JS = (
    'var e=document.querySelector(\'input[name="cf-turnstile-response"]\');'
    'return e ? String(e.value) : "";'
)
TURNSTILE_POLL_STEP = 2      # 轮询令牌的间隔秒数
MATH_VALUE_JS = (
    'var e=document.querySelector(\'input[name="math_answer"]\');'
    'return e ? String(e.value) : "";'
)

def set_math_answer(sb, answer):
    """填数学答案并读回确认。
    update_text 偶尔填不进去，表面看不出——提交后才被服务端判成 wrong_answer。
    读回不一致就 JS 直设 value 兜底；仍不一致则抛真错误，别等到提交才知道。
    """
    want = str(answer)
    sb.update_text('input[name="math_answer"]', want)
    got = sb.execute_script(MATH_VALUE_JS)
    if got != want:
        js = (
            'var e=document.querySelector(\'input[name="math_answer"]\');'
            'e.value="' + want + '";'
            'e.dispatchEvent(new Event("input",{bubbles:true}));'
        )
        sb.execute_script(js)
        time.sleep(1)
        got = sb.execute_script(MATH_VALUE_JS)
    print(f"    答案填入读回: {got}")
    if got != want:
        raise RuntimeError(f"数学答案未填入（期望 {want}，实际 {got!r}）")

def sb_proxy():
    """requests 用的 socks5h:// 换成 Chrome --proxy-server 认识的 socks5://"""
    return PROXY_URL.replace("socks5h://", "socks5://") or None

def solve_math(a, op, b):
    a, b = int(a), int(b)
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op in ("*", "×"):
        return a * b
    if op in ("/", "÷"):
        if b == 0:
            raise ValueError("除数为 0")
        if a % b:
            raise ValueError(f"算式不能整除: {a} ÷ {b}")
        return a // b   # 题面限制 0..100，整除即可
    if op == "%":
        if b == 0:
            raise ValueError("取模除数为 0")
        return a % b
    raise ValueError(f"未知运算符 {op}")

def _looks_like_expr(text):
    try:
        solve_math_expr(text)
        return True
    except Exception:
        return False

def read_math_question(html):
    """取出算式原文。
    页面里用 <strong> 的不止算式（标题/提示也会用），原来直接取第一个 <strong>
    会拿到 "Quick Verification" 这种文本 —— 逐个候选验证，能算出来的才算。
    """
    candidates = [re.sub(r'\s+', ' ', m.group(1)).strip() for m in VERIFY_STRONG_RE.finditer(html)]
    plain = re.sub(r'<[^>]+>', ' ', html)
    candidates += [re.sub(r'\s+', ' ', m).strip() for m in VERIFY_TEXT_RE.findall(plain)]
    for c in candidates:
        if _looks_like_expr(c):
            return c
    raise RuntimeError(f"验证页未找到数学题（候选: {candidates[:3]}）")

def solve_math_expr(expr):
    """标准优先级：先 × ÷ %，再 + -，同级左到右。
    纯同优先级链（'2 + 2 + 1'）和原来的左到右结果一样；
    混排（'2 + 2 * 3'）按数学优先级，和页面自己 eval 的口径一致
    （原来左到右把 '2 + 2 * 3' 算成 12）。
    """
    s = re.sub(r'\s+', ' ', expr).strip()
    if not MATH_EXPR_RE.match(s):
        raise ValueError(f"算式不完整或不合法: {expr!r}")
    tokens = MATH_TOKEN_RE.findall(s)        # 数字和运算符交替，长度必为奇数
    nums = [int(tokens[0])]
    ops = []
    for i in range(1, len(tokens) - 1, 2):
        ops.append(tokens[i])
        nums.append(int(tokens[i + 1]))
    # 第一遍：× ÷ %
    j = 0
    while j < len(ops):
        if ops[j] in ("*", "×", "/", "÷", "%"):
            nums[j] = solve_math(nums[j], ops[j], nums[j + 1])
            del nums[j + 1]
            del ops[j]
        else:
            j += 1
    # 第二遍：+ - 左到右
    acc = nums[0]
    for op, n in zip(ops, nums[1:]):
        acc = solve_math(acc, op, n)
    return acc

def solve_math_expr_ltr(expr):
    """纯左到右求值（备选口径）。HAR 里只见到同级运算（'3 + 3'），看不出页面那边
    对混排（'2 + 2 * 3'）是按优先级还是按顺序算的，所以重试时两种都试。"""
    s = re.sub(r'\s+', ' ', expr).strip()
    if not MATH_EXPR_RE.match(s):
        raise ValueError(f"算式不完整或不合法: {expr!r}")
    tokens = MATH_TOKEN_RE.findall(s)
    acc = int(tokens[0])
    for i in range(1, len(tokens) - 1, 2):
        acc = solve_math(acc, tokens[i], int(tokens[i + 1]))
    return acc

def math_answer_candidates(expr):
    """候选答案列表：第一个是标准优先级；结果不同再追加左到右口径。
    验证页重试时换着用，不用赌页面那边是哪种算法。"""
    std = solve_math_expr(expr)
    out = [std]
    try:
        ltr = solve_math_expr_ltr(expr)
        if ltr != std:
            out.append(ltr)
    except Exception:
        pass
    return out

VERIFY_CODE_RETRY = 3        # Discord 授权码过期时重拿 code 的轮数
TURNSTILE_START_WAIT = 6     # 先等 auto 模式自己出令牌的秒数
TURNSTILE_CLICK_GAP = 15     # 点过之后多久没出令牌再点一次
TURNSTILE_DEADLINE = 40      # 单次验证最多等令牌秒数（整段必须远小于授权码寿命）

def wait_turnstile_token(sb):
    """等 Turnstile 令牌。auto 模式常自己出；短间隔轮询，别用 4s×15 把授权码拖过期。"""
    start = time.time()
    deadline = start + TURNSTILE_DEADLINE
    clicked_at = 0.0
    token = ""
    while time.time() < deadline:
        token = sb.execute_script(TURNSTILE_TOKEN_JS)
        if len(token) > 50:
            return token
        now = time.time()
        if clicked_at == 0.0 and now - start >= TURNSTILE_START_WAIT:
            sb.uc_gui_click_captcha()
            clicked_at = now
            print("    Turnstile 未自出，已点一次复选框，继续等...")
        elif clicked_at and now - clicked_at >= TURNSTILE_CLICK_GAP:
            sb.uc_gui_click_captcha()
            clicked_at = now
            print("    Turnstile 仍未放行，再点一次...")
        time.sleep(TURNSTILE_POLL_STEP)
    return token

def _pass_quick_verification(sb):
    """在当前验证页上过 Quick Verification。
    返回 (html, final_url)；'expired' 表示 Discord 授权码在验证期间过期了（应重拿 code）。"""
    for attempt in range(1, 5):
        if not sb.is_element_present('input[name="math_answer"]'):
            break          # 没有验证页，登录已直接完成
        print(f"[C2] Quick Verification（第 {attempt} 次）...")

        expr = read_math_question(sb.get_page_source())
        answers = math_answer_candidates(expr)
        answer = answers[(attempt - 1) % len(answers)]
        extra = f"（候选 {answers}，本轮用第 {(attempt - 1) % len(answers) + 1} 个）" if len(answers) > 1 else ""
        print(f"    题目 {expr} = {answer}{extra}")
        if not 0 <= answer <= 100:
            print(f"    ⚠️ 答案 {answer} 超出页面答案框的 0..100 范围（HAR: min=0 max=100）")

        set_math_answer(sb, answer)
        sb.execute_script("document.querySelector('.cf-turnstile').scrollIntoView({block:'center'})")

        # 令牌失败就重试：CF 偶发不给放行（今天两次 schedule 都死在这），
        # 一次拿不到直接 raise 会让整次运行白挂。
        token = wait_turnstile_token(sb)
        if len(token) <= 50:
            raise RuntimeError("Turnstile 令牌未获取")
        print(f"    Turnstile 令牌长度 {len(token)}，提交中...")
        # 错误页把「答案错」和「令牌被拒」混在同一页面，提交前再读一次答案好区分
        before = sb.execute_script(MATH_VALUE_JS)
        if before != str(answer):
            print(f"    ⚠️ 提交前答案已不是 {answer}: {before!r}")

        sb.click('button[type="submit"]')
        time.sleep(3)

        cur = sb.get_current_url()
        if '/error/auth_expired' in cur:
            # 服务端此时才拿 code 去 Discord 换 token；整段耗时超过码寿命就是这里
            return 'expired'

    # 提交 4 次还停在验证页，别静悄悄落进后面的 Dashboard 判定
    if sb.is_element_present('input[name="math_answer"]'):
        raise RuntimeError("Quick Verification 提交 4 次后仍停在验证页")

    final_url = sb.get_current_url()
    print(f"    验证后URL: {mask_url(final_url)}")
    if '/error/vpn' in final_url:
        raise RuntimeError("访问被拦截 (VPN error page)")
    if '/error/' in final_url:
        raise RuntimeError(f"登录失败: {final_url}")

    sb.open("https://optiklink.net/")
    sb.wait_for_ready_state_complete()
    time.sleep(2)
    return sb.get_page_source(), sb.get_current_url()

def browser_login(session, oauth_params):
    """浏览器登录：预热浏览器 → 拿 Discord 授权码 → 打开回调页过 Quick Verification。

    关键时序：Discord 授权码寿命很短（实测 2 分 15 秒的验证耗时被判 /error/auth_expired，
    服务端是在验证提交后才拿 code 去换 token 的）。
    所以 Chrome 启动 + UC 重连（~25s）必须在拿 code 之前预热掉，验证本身也要快；
    真过期了（令牌慢）就重拿一个 code 再来，而不是让整次运行失败。
    """
    try:
        from seleniumbase import SB
    except ImportError:
        raise RuntimeError("缺少 seleniumbase：pip install seleniumbase（并需本机装有 Chrome）")

    kwargs = {"uc": True, "test": True, "locale": "en", "raise_test_failure": True}
    proxy = sb_proxy()
    if proxy:
        print(f"    代理: {proxy}")
        kwargs["proxy"] = proxy

    # raise_test_failure=True：test 模式下 SB 默认吞掉块内异常（只打印 traceback），
    # 真错误会被换成 "cannot unpack non-iterable NoneType object"，TG 报告全是错的。
    with SB(**kwargs) as sb:
        print("[C] 预热浏览器（先把启动/代理/CF clearance 花掉）...")
        sb.uc_open_with_reconnect("https://optiklink.net/", reconnect_time=5.0)
        time.sleep(1)

        for attempt in range(1, VERIFY_CODE_RETRY + 1):
            callback_url = discord_authorize(session, oauth_params)
            print(f"[C] 浏览器登录（第 {attempt}/{VERIFY_CODE_RETRY} 次）: {mask_url(callback_url)}")
            sb.uc_open_with_reconnect(callback_url, reconnect_time=5.0)
            time.sleep(2)
            res = _pass_quick_verification(sb)
            if res != 'expired':
                return res
            print("    ⚠️ Discord 授权码过期（/error/auth_expired），重拿 code 再试...")
        raise RuntimeError("Discord 授权码连续过期：验证没在有效期内完成")

def check_dashboard_html(html, final_url):
    """Dashboard检测 - 判断逻辑保持原始不变"""
    info = {"logged_in": False, "username": "N/A", "expire_date": EXPIRE_DATE_RAW, "running_servers": "N/A"}

    # 原始判断逻辑
    if "DASHBOARD" in html.upper() and "/error/" not in final_url:
        info["logged_in"] = True
        m = re.search(r'Welcome\s+<[^>]+>([^<]+)</[^>]+>\s+to your Dashboard', html, re.I)
        if m:
            info["username"] = m.group(1)
        m2 = re.search(r'(\d+)\s+servers?', html, re.I)
        if m2:
            info["running_servers"] = m2.group(1)
        # 提取到期日期（原来 \d{2}\.\d{2}\.\d{4} 只认补零写法，'1.5.2027' 会漏）
        m3 = re.search(r'(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)', html)
        if m3:
            info["expire_date"] = f"{int(m3.group(1)):02d}.{int(m3.group(2)):02d}.{m3.group(3)}"
            print(f"    提取到期日期: {info['expire_date']}")
    return info

# ─────────────────────────────────────────────────────────────
# 服务器保活（Pterodactyl）
# ─────────────────────────────────────────────────────────────
def panel_headers():
    return {"Authorization": f"Bearer {PANEL_API_KEY}", "Accept": "application/json"}

def get_server_identifier(session):
    if PANEL_SERVER_ID:
        return PANEL_SERVER_ID
    r = session.get(f"{PANEL_URL}/api/client", headers=panel_headers(), timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"获取服务器列表失败 HTTP {r.status_code}")
    servers = r.json().get("data", [])
    if not servers:
        raise RuntimeError("无服务器")
    return servers[0]["attributes"]["identifier"]

def get_server_status(session, identifier):
    r = session.get(f"{PANEL_URL}/api/client/servers/{identifier}/resources",
                    headers=panel_headers(), timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"状态查询失败 HTTP {r.status_code}")
    return r.json()["attributes"]["current_state"]

def send_power_action(session, identifier, action):
    r = session.post(f"{PANEL_URL}/api/client/servers/{identifier}/power",
                     headers=panel_headers(), json={"signal": action}, timeout=15)
    if r.status_code not in (200,204):
        raise RuntimeError(f"电源指令失败 HTTP {r.status_code}")

def check_and_start_server(session):
    result = {"skipped": True, "server_id": "", "status_before": "unknown", "status_after": "unknown", "action_taken": "none"}
    if not PANEL_API_KEY:
        return result
    result["skipped"] = False
    try:
        identifier = get_server_identifier(session)
        result["server_id"] = identifier
        status = get_server_status(session, identifier)
        result["status_before"] = status
        if status.lower() == "offline":
            send_power_action(session, identifier, "start")
            result["action_taken"] = "start"
            deadline = time.time() + SERVER_START_WAIT
            while time.time() < deadline:
                time.sleep(5)
                new_status = get_server_status(session, identifier)
                if new_status.lower() in ("starting", "running"):
                    result["status_after"] = new_status
                    break
            else:
                result["status_after"] = get_server_status(session, identifier)
        else:
            result["status_after"] = status
    except Exception as e:
        result["error"] = str(e)
    return result

# ─────────────────────────────────────────────────────────────
# 构建简洁报告
# ─────────────────────────────────────────────────────────────
def build_report(info, server_result):
    now = datetime.now(timezone.utc)
    status = "✅ 登录成功" if info["logged_in"] else "❌ 登录失败"
    days_left = "N/A"
    try:
        # 按日期比不按时刻比：到期日当天 00:00 之后 (expire - now).days 会显示 -1
        expire_date = datetime.strptime(info["expire_date"], "%d.%m.%Y").date()
        days_left = str((expire_date - now.date()).days)
    except (TypeError, ValueError):
        pass

    lines = [
        f"## OptikLink 自动登录报告",
        f"**状态**: {status}",
        f"**用户名**: {info['username']}",
        f"**服务到期**: {info['expire_date']}",
        f"**剩余天数**: {days_left} 天",
        f"**执行时间**: {now.strftime('%Y-%m-%d %H:%M:%S')} UTC",
    ]
    if not server_result.get("skipped"):
        if "error" in server_result:
            lines.append(f"**服务器保活**: ❌ {server_result['error'][:100]}")
            if server_result.get("status_before") not in (None, "", "unknown"):
                lines.append(f"**启动前状态**: {server_result['status_before']}")
            if server_result.get("action_taken") == "start":
                lines.append("**操作**: ▶️ 已发送启动指令")
        else:
            lines.append(f"**服务器ID**: {server_result['server_id']}")
            lines.append(f"**启动前状态**: {server_result['status_before']}")
            lines.append(f"**启动后状态**: {server_result['status_after']}")
            if server_result['action_taken'] == 'start':
                lines.append("**操作**: ▶️ 已自动启动")
    return "\n".join(lines)

# ─────────────────────────────────────────────────────────────
# 主函数（含重试逻辑）
# ─────────────────────────────────────────────────────────────
def main():
    print("="*55)
    print("OptikLink 自动登录 v6.1 (浏览器过 Turnstile 版)")
    print("="*55)

    print("\n========== 开始执行 ==========")
    session = create_session()
    info = {"logged_in": False, "username": "N/A", "expire_date": EXPIRE_DATE_RAW, "running_servers": "N/A"}
    server_result = {"skipped": True}

    try:
        oauth_params = discover_oauth_params(session)
        # browser_login 内部自己调 discord_authorize 拿 code（预热浏览器后才拿，
        # 授权码不会因为 Chrome 启动 + Turnstile 重试而耗尽）
        html, final_url = browser_login(session, oauth_params)
        print(f"[D] Dashboard... 最终URL: {mask_url(final_url)}")
        info = check_dashboard_html(html, final_url)
        if not info["logged_in"]:
            raise RuntimeError("Dashboard 未识别为登录状态")
        # 登录确认了再动服务器，避免登录本身失败时还去发电源指令
        server_result = check_and_start_server(session)
    except Exception as e:
        error_msg = str(e)
        print(f"❌ 执行失败: {error_msg}")
        report = build_report(info, server_result)
        tg_send("❌ OptikLink 签到失败", f"**错误**: {error_msg[:300]}\n\n{report}")
        print("\n❌ 最终失败，退出。")
        sys.exit(1)

    print("✅ 执行成功！")
    report = build_report(info, server_result)
    tg_send("✅ OptikLink 签到成功", report)

if __name__ == "__main__":
    main()
