import os
import json
import time
import re
import requests
import hashlib
import base64
import sys
import random
import subprocess
from datetime import datetime, timedelta
from urllib.parse import urlparse
from DrissionPage import Chromium, ChromiumOptions

TG_BOT_TOKEN = os.environ.get('TG_BOT_TOKEN')
TG_CHAT_ID = os.environ.get('TG_CHAT_ID')
PROXY_URL = os.environ.get('PROXY_URL')
PROXY_SERVER = "127.0.0.1:8080" if PROXY_URL else None

def sanitize_log(text):
    """脱敏日志中的敏感凭据与 Token"""
    if not text:
        return ""
    text = str(text)
    if TG_BOT_TOKEN:
        text = text.replace(TG_BOT_TOKEN, "***")
    if PROXY_URL:
        text = text.replace(PROXY_URL, "***")
    return text

def mask_username(username):
    """脱敏用户名与邮箱地址，防止在公开日志中泄露"""
    if not username:
        return "unknown"
    if "@" in username:
        name, domain = username.split("@", 1)
        if len(name) <= 2:
            m_name = name[0] + "*"
        else:
            m_name = name[0] + "*" * (len(name) - 2) + name[-1]
        return f"{m_name}@{domain}"
    if len(username) <= 2:
        return username[0] + "*"
    return username[0] + "*" * (len(username) - 2) + username[-1]

RUN_RESULTS = []

def record_result(username, status, detail=''):
    """记录单账号处理结果，供末尾汇总与通知解析使用。
    status: renewed（已续期）/ not_due（未到续期时间）/ failed（失败）"""
    RUN_RESULTS.append({
        'user': mask_username(username),
        'status': status,
        'detail': detail or ''
    })

def normalize_renewal_date(date_str):
    """把 '17 December' / 'August 24, 2026' 等日期统一成 YYYY-MM-DD。"""
    if not date_str:
        return ''
    raw = str(date_str).strip().replace('.', '')
    if re.search(r'\b(19|20)\d{2}\b', raw):
        for fmt in ('%d %B %Y', '%B %d, %Y', '%d %b %Y', '%b %d, %Y'):
            try:
                return datetime.strptime(raw, fmt).strftime('%Y-%m-%d')
            except Exception:
                pass
        return raw
    for fmt in ('%d %B', '%B %d', '%d %b', '%b %d'):
        try:
            dt = datetime.strptime(raw, fmt).replace(year=datetime.now().year)
            if dt.date() < (datetime.now().date() - timedelta(days=1)):
                dt = dt.replace(year=dt.year + 1)
            return dt.strftime('%Y-%m-%d')
        except Exception:
            pass
    return raw

def page_text(page) -> str:
    """安全提取整页可见文本（用于子串匹配，避免精确 text: 漏匹配）。"""
    try:
        body = page.ele("tag:body", timeout=2)
        return (body.text or "") if body else ""
    except Exception:
        return ""

def extract_renewal_date(text):
    """从文本中提取续期相关日期，返回字符串或 None。

    优先匹配 'as of <date>'（未到续期时间的官方提示），
    其次匹配通用英文日期（如 August 24, 2026 / 24 August 2026）。
    """
    if not text:
        return None
    m = re.search(r'as of\s+([^()\n]+?)\s*\(', text)
    if m:
        return m.group(1).strip()
    m = re.search(r'as of\s+(.+)', text)
    if m:
        return m.group(1).strip()
    m = re.search(r'\b([A-Za-z]{3,9}\.?\s+\d{1,2},?\s*\d{4})\b', text)
    if m:
        return m.group(1).strip()
    return None

def send_tg_message(text, photo_path=None):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/"
    try:
        if photo_path and os.path.exists(photo_path):
            with open(photo_path, 'rb') as f:
                requests.post(url + "sendPhoto", data={"chat_id": TG_CHAT_ID, "caption": text}, files={"photo": f}, timeout=10)
        else:
            requests.post(url + "sendMessage", data={"chat_id": TG_CHAT_ID, "text": text}, timeout=10)
    except Exception as e:
        safe_err = sanitize_log(e)
        print(f"Telegram 推送异常 (已脱敏): {safe_err}")

def solve_altcha_pow(challenge_data):
    try:
        algorithm = challenge_data.get('algorithm', 'SHA-256')
        challenge = challenge_data.get('challenge')
        salt = challenge_data.get('salt')
        signature = challenge_data.get('signature')
        maxnumber = challenge_data.get('maxnumber', 1000000)

        for num in range(maxnumber + 1):
            test_str = f"{salt}{num}"
            h = hashlib.sha256(test_str.encode('utf-8')).hexdigest()
            if h == challenge:
                payload = {
                    "algorithm": algorithm,
                    "challenge": challenge,
                    "number": num,
                    "salt": salt,
                    "signature": signature
                }
                return base64.b64encode(json.dumps(payload).encode('utf-8')).decode('utf-8')
    except Exception as e:
        print(f"Altcha PoW 求解出错: {sanitize_log(e)}")
    return None

def turnstile_diag(page, tag):
    """抓取页面与 Turnstile 组件的关键状态，便于定位卡点。"""
    try:
        info = page.run_js("""return (() => {
            const out = { title: document.title, url: location.href };
            out.justMoment = document.title.includes('Just a moment') || !!document.querySelector('#challenge-running');
            const w = document.querySelector('.cf-turnstile');
            out.widget = !!w;
            if (w) {
                out.widgetHTML = (w.outerHTML || '').slice(0, 260);
                const sr = w.shadowRoot;
                out.shadowIframe = !!(sr && sr.querySelector('iframe'));
            }
            const resp = document.querySelector('input[name="cf-turnstile-response"]');
            out.respInput = !!resp;
            if (resp) out.respValLen = (resp.value || '').length;
            out.iframeCount = document.querySelectorAll('iframe').length;
            try { out.tsResp = (typeof turnstile !== 'undefined' && turnstile.getResponse && turnstile.getResponse()) ? 'present' : 'null'; }
            catch (e) { out.tsResp = 'err:' + e.message; }
            return out;
        })()""")
        print(f"[TS:{tag}] {info}")
        if info is None:
            print(f"[TS:{tag}] 诊断返回 None：DrissionPage run_js 未回传对象（需顶层 return）")
    except Exception as e:
        print(f"[TS:{tag}] 诊断失败: {sanitize_log(e)}")


def click_turnstile_shadow_input(page):
    """多策略定位并点击 Turnstile 复选框（移植自 JustRunMy.App 方案）。
    返回 True 表示已执行点击；False 表示未找到可点击目标（invisible 变体常见）。"""
    iframe = None

    # 1. 通过响应隐藏域父级查找 iframe（classic 变体）
    try:
        challenge_solution = page.ele("@name=cf-turnstile-response", timeout=2)
        if challenge_solution:
            challenge_wrapper = challenge_solution.parent()
            if challenge_wrapper:
                sr = getattr(challenge_wrapper, "shadow_root", None)
                if sr:
                    iframe = sr.ele("tag:iframe", timeout=2)
                if not iframe:
                    iframe = challenge_wrapper.ele("tag:iframe", timeout=2)
    except Exception:
        iframe = None

    # 2. 回退到按 src 匹配 Turnstile / Cloudflare iframe
    if not iframe:
        for selector in (
            'xpath://iframe[contains(@src, "cloudflare") or contains(@src, "turnstile") or contains(@src, "challenge")]',
            'css:iframe[src*="challenges.cloudflare.com"]',
            'css:iframe[src*="turnstile"]',
            'tag:iframe',
        ):
            try:
                found = page.ele(selector, timeout=2)
                if found:
                    iframe = found
                    break
            except Exception:
                continue

    if not iframe:
        return False

    # 3. 注入 MouseEvent 坐标补丁 + webdriver 伪装（绕过 screenX/screenY 检测）
    try:
        iframe.run_js("""
            try { Object.defineProperty(navigator, 'webdriver', { get: () => false }); } catch(e) {}
            function getRandomInt(min, max) {
                return Math.floor(Math.random() * (max - min + 1)) + min;
            }
            Object.defineProperty(MouseEvent.prototype, 'screenX', { value: getRandomInt(800, 1200) });
            Object.defineProperty(MouseEvent.prototype, 'screenY', { value: getRandomInt(400, 600) });
        """)
    except Exception:
        pass

    # 4. 在 iframe 中定位并点击 checkbox
    challenge_button = None
    try:
        challenge_body = iframe.ele("tag:body", timeout=2)
        if challenge_body:
            body_sr = getattr(challenge_body, "shadow_root", None)
            if body_sr:
                challenge_button = body_sr.ele("tag:input", timeout=2) \
                    or body_sr.ele("css:input[type=checkbox]", timeout=2)
            if not challenge_button:
                challenge_button = challenge_body.ele("tag:input", timeout=2) \
                    or challenge_body.ele("css:input[type=checkbox]", timeout=2)
    except Exception:
        pass

    if not challenge_button:
        try:
            challenge_button = iframe.ele("tag:input", timeout=2) \
                or iframe.ele("css:input[type=checkbox]", timeout=2)
        except Exception:
            pass

    if challenge_button:
        challenge_button.click()
        print("  已执行 Turnstile checkbox 点击")
        return True
    else:
        try:
            iframe.click()
            print("  已执行 Turnstile iframe 点击")
            return True
        except Exception:
            pass

    return False


def click_turnstile_widget(page):
    """用真实鼠标事件点击 flexible/visible 型 Turnstile 组件左侧复选框。
    Cyqle 中的 Turnstile 组件渲染在 closed shadow DOM 内，元素定位难以命中，
    直接按组件外框坐标点击更可靠。"""
    try:
        rect = page.run_js("""
            var w = document.querySelector('.cf-turnstile');
            if (!w) return null;
            var r = w.getBoundingClientRect();
            if (!r || r.width < 50 || r.height < 20) return null;
            return [r.x, r.y, r.width, r.height];
        """)
    except Exception:
        return False
    if not rect or len(rect) != 4:
        return False
    try:
        x, y, w, h = [float(v) for v in rect]
        # 复选框中心约位于组件左侧 12.5% 宽度、垂直居中位置
        page.actions.move_to((x + w * 0.5, y + h * 0.5)) \
                    .move_to((x + w * 0.125, y + h * 0.5), duration=0.4) \
                    .click()
        return True
    except Exception:
        return False


def solve_turnstile(page, timeout_sec=30):
    print("开始检测 Turnstile...")
    turnstile_diag(page, "init")

    ts_exists = page.ele('@name=cf-turnstile-response', timeout=2) or page.ele('css:.cf-turnstile', timeout=1)
    if not ts_exists:
        print("[TS] 页面未找到 cf-turnstile 组件（可能前置盾尚未渲染 / 未加载此组件）")
        turnstile_diag(page, "no-turnstile")
        return False

    try:
        page.run_js("try { turnstile.reset() } catch(e) { }")
    except Exception as e:
        print(f"[TS] turnstile.reset 异常(可忽略): {sanitize_log(e)}")

    clicked = False
    next_click_at = 0
    for i in range(timeout_sec):
        try:
            # 优先: 隐藏 input 的 value（invisible 模式），再试 turnstile.getResponse()
            hidden_val = page.run_js(
                "try { var i=document.querySelector('input[name=cf-turnstile-response]'); return i?i.value:null } catch(e){return null}")
            turnstileResponse = page.run_js("try { return turnstile.getResponse() } catch(e) { return null }")
            if hidden_val and len(hidden_val) > 20:
                print(f"[TS] 隐藏 input 已写入 token (len={len(hidden_val)})")
                return True
            if turnstileResponse and len(turnstileResponse) > 20:
                print(f"[TS] 已拿到 token (len={len(turnstileResponse)})")
                return True

            # 多策略定位并点击复选框（移植自 JustRunMy.App）。
            # invisible/flexible 变体无复选框时返回 False，此时只能等
            # Cloudflare 后台把 token 写进隐藏 input；节流为每 5 秒尝试一次。
            if time.time() >= next_click_at:
                if click_turnstile_widget(page):
                    print(f"[TS] iter {i}: 已执行 Turnstile 复选框点击")
                    clicked = True
                elif click_turnstile_shadow_input(page):
                    print(f"[TS] iter {i}: 已执行 Turnstile shadow-input 点击")
                    clicked = True
                elif i % 5 == 0:
                    print(f"[TS] iter {i}: 暂无可点击目标（invisible/flexible 变体），等待后台下发 token")
                next_click_at = time.time() + 5
        except Exception as e:
            if i % 5 == 0:
                print(f"[TS] iter {i}: 定位/点击失败: {sanitize_log(e)}")
        time.sleep(1)

    print("[TS] 验证超时。")
    turnstile_diag(page, "timeout")
    if clicked:
        print("[TS] 已点击复选框但 token 仍未返回：常见原因是出口 IP 被风控 "
              "(数据中心 IP / 前置盾)，可检查代理是否为住宅/干净 IP")
    else:
        print("[TS] 全程未拿到 token：katabump 用 invisible/flexible 变体，组件内无复选框可点，"
              "只能等 Cloudflare 后台下发，而本环境未签发（respValLen=0）。"
              "首要嫌疑是代理出口为数据中心 IP / 自动化被识别，建议换住宅或干净 IP。")
    return False

def handle_altcha(page):
    print("检查弹窗内是否有 Altcha...")
    try:
        altcha_widget = page.ele('css:#renew-modal altcha-widget', timeout=5)
        if not altcha_widget:
            altcha_widget = page.ele('tag:altcha-widget', timeout=2)

        if not altcha_widget:
            print("未发现 Altcha 组件。")
            return True

        print("找到了 Altcha 组件，等待其加载与可见...")
        altcha_widget.wait.displayed(timeout=3)

        # 1. 模拟真实用户交互点击 Altcha 组件内部 label / checkbox
        page.run_js("""
            (() => {
                const widget = document.querySelector('#renew-modal altcha-widget') || document.querySelector('altcha-widget');
                if (!widget) return;
                const root = widget.shadowRoot || widget;
                const target = root.querySelector('label') || root.querySelector('.altcha-checkbox') || root.querySelector('input[type="checkbox"]') || widget;
                if (target) {
                    ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(evt => {
                        target.dispatchEvent(new MouseEvent(evt, { bubbles: true, cancelable: true, composed: true, view: window }));
                    });
                    if (typeof target.click === 'function') target.click();
                }
            })();
        """)
        
        # 2. 轮询检测是否已原生计算完成验证
        for _ in range(6):
            time.sleep(1)
            status = page.run_js("""
                (() => {
                    const widget = document.querySelector('#renew-modal altcha-widget') || document.querySelector('altcha-widget');
                    if (!widget) return { state: 'not_found' };
                    const root = widget.shadowRoot || widget;
                    const container = root.querySelector('.altcha');
                    const state = (container && container.getAttribute('data-state')) || widget.getAttribute('data-state') || widget.state;
                    const val = widget.value || (root.querySelector('input[name="altcha"]') ? root.querySelector('input[name="altcha"]').value : null);
                    return { state: state, hasValue: !!(val && val.length > 10) };
                })();
            """)
            if status and (status.get('state') == 'verified' or status.get('hasValue')):
                print("✅ ALTCHA 原生算力验证通过！")
                return True

        # 3. 兜底策略：调用 Python 进行极速 PoW 算法求解并注入 Payload
        print("ALTCHA 原生未完成，启动 Python 极速 PoW 算法求解与注入...")
        challenge_url = page.run_js("""
            (() => {
                const widget = document.querySelector('#renew-modal altcha-widget') || document.querySelector('altcha-widget');
                const url = widget ? (widget.getAttribute('challengeurl') || widget.challengeurl) : '';
                return typeof url === 'string' && url ? url : '';
            })();
        """) or "https://dashboard.katabump.com/api-client/altcha-challenge"

        # 该 challenge 接口需要登录态，必须通过浏览器上下文（携带 Cookie）获取
        challenge_data = None
        try:
            js_fetch = (
                "fetch(%s, {headers: {'Accept': 'application/json'}, credentials: 'include'})"
                ".then(r => r.text())" % json.dumps(challenge_url)
            )
            cdp_res = page.run_cdp(
                "Runtime.evaluate",
                expression=js_fetch,
                awaitPromise=True,
                returnByValue=True,
            )
            raw_text = ((cdp_res or {}).get("result") or {}).get("value") or ""
            if raw_text:
                challenge_data = json.loads(raw_text)
        except Exception as e:
            print(f"浏览器上下文获取 ALTCHA challenge 失败: {sanitize_log(e)}")

        if not challenge_data:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            }
            resp = requests.get(challenge_url, headers=headers, timeout=10)
            if resp.status_code == 200:
                challenge_data = resp.json()

        if challenge_data:
            payload_b64 = solve_altcha_pow(challenge_data)
            if payload_b64:
                print("PoW 求解成功，注入 Payload 到组件...")
                injected = page.run_js(f"""
                    ((payload) => {{
                        const widget = document.querySelector('#renew-modal altcha-widget') || document.querySelector('altcha-widget');
                        if (!widget) return false;
                        const root = widget.shadowRoot || widget;
                        
                        widget.value = payload;
                        
                        let hiddenInput = root.querySelector('input[name="altcha"]');
                        if (!hiddenInput) {{
                            hiddenInput = document.createElement('input');
                            hiddenInput.type = 'hidden';
                            hiddenInput.name = 'altcha';
                            widget.appendChild(hiddenInput);
                        }}
                        hiddenInput.value = payload;
                        hiddenInput.dispatchEvent(new Event('input', {{ bubbles: true, composed: true }}));
                        hiddenInput.dispatchEvent(new Event('change', {{ bubbles: true, composed: true }}));

                        const container = root.querySelector('.altcha');
                        if (container) container.setAttribute('data-state', 'verified');
                        widget.setAttribute('data-state', 'verified');
                        
                        const cb = root.querySelector('input[type="checkbox"]');
                        if (cb) {{
                            cb.checked = true;
                        }}
                        
                        widget.dispatchEvent(new CustomEvent('verified', {{ detail: {{ payload: payload }}, bubbles: true, composed: true }}));
                        widget.dispatchEvent(new CustomEvent('statechange', {{ detail: {{ state: 'verified' }}, bubbles: true, composed: true }}));
                        return true;
                    }})('{payload_b64}');
                """)
                if injected:
                    print("✅ ALTCHA 算力 Payload 注入完成！")
                    time.sleep(1)
                    return True
    except Exception as e:
        print(f"处理 Altcha 发生异常: {sanitize_log(e)}")
    return False

# 反自动化检测注入脚本：在文档加载前运行，抹除 webdriver 痕迹、
# 随机化 MouseEvent screenX/Y（绕过 Turnstile 坐标检测）、伪装语言。
STEALTH_INIT_JS = """
(function() {
  try { Object.defineProperty(navigator, 'webdriver', { get: () => false }); } catch (e) {}
  try { Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] }); } catch (e) {}
  try {
    function getRandomInt(min, max) { return Math.floor(Math.random() * (max - min + 1)) + min; }
    Object.defineProperty(MouseEvent.prototype, 'screenX', { value: getRandomInt(800, 1200) });
    Object.defineProperty(MouseEvent.prototype, 'screenY', { value: getRandomInt(400, 600) });
  } catch (e) {}
})();
"""

def _cdp_ready(port):
    """检查指定 CDP 端口是否已就绪"""
    try:
        return requests.get(f'http://127.0.0.1:{port}/json/version', timeout=1).status_code == 200
    except Exception:
        return False

def _resolve_browser_path():
    """按环境变量与常见路径查找可用的 Chrome/Chromium 可执行文件"""
    for candidate in (
        os.environ.get('CYQLE_BROWSER_BIN'),
        '/opt/brave.com/brave/brave',
        os.environ.get('CHROME_PATH'),
        '/usr/bin/google-chrome',
        '/usr/bin/chromium',
        '/usr/bin/chromium-browser',
        '/usr/local/bin/google-chrome',
    ):
        if candidate and os.path.exists(candidate):
            return candidate
    return None

def _is_wrapper_binary(path):
    """判断是否为 Cyqle 等环境中固定端口的浏览器包装器"""
    try:
        return os.path.basename(os.path.realpath(path)) == 'browser'
    except Exception:
        return False

def _configure_common_args(co):
    co.set_argument('--disable-blink-features=AutomationControlled')
    co.set_argument('--start-maximized')
    co.set_argument('--no-first-run')
    co.set_argument('--no-default-browser-check')
    co.set_argument('--disable-infobars')
    co.set_argument('--lang=en-US')
    co.set_argument('--disable-popup-blocking')
    co.set_argument('--disable-background-networking')
    co.set_argument('--disable-sync')
    co.set_argument('--disable-default-apps')
    co.set_argument('--disable-component-update')

def create_browser():
    """创建并配置独立的 Chromium 实例，确保账号间 Session 完全隔离"""
    co = ChromiumOptions()
    browser_path = _resolve_browser_path()

    # Cyqle 包装器回退：google-chrome 包装器固定以 CDP 9222 启动浏览器，不支持 auto_port()
    if browser_path and _is_wrapper_binary(browser_path):
        cdp_port = int(os.environ.get('CYQLE_CDP_PORT', '9222'))
        if not _cdp_ready(cdp_port):
            subprocess.Popen(
                [browser_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            for _ in range(60):
                if _cdp_ready(cdp_port):
                    break
                time.sleep(0.5)
        if not _cdp_ready(cdp_port):
            raise RuntimeError(f'浏览器 CDP 端口 {cdp_port} 在 30 秒内未就绪')
        co.set_local_port(cdp_port)
        if PROXY_SERVER:
            co.set_proxy(PROXY_SERVER)
            print(f"Using proxy: {PROXY_SERVER}")
        return Chromium(co)

    # Cyqle 等环境：优先直接启动真实 Brave 二进制，保留正常 UA 与可控参数，
    # 避免包装器加载的 privacy-guard 扩展改写 UA 导致 Turnstile 无法签发 token。
    if browser_path:
        co.set_browser_path(browser_path)
        if os.path.realpath(browser_path) == '/opt/brave.com/brave/brave':
            co.set_argument('--no-sandbox')
            co.set_argument('--window-size=1365,912')
            co.set_argument('--lang=en-US')
    co.auto_port()
    EXTENSION_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "CDP_patcher", "turnstilePatch"))
    if os.path.exists(EXTENSION_PATH):
        co.add_extension(EXTENSION_PATH)
        print(f"Loaded Turnstile CDP extension from {EXTENSION_PATH}")
    if PROXY_SERVER:
        co.set_proxy(PROXY_SERVER)
        print(f"Using proxy: {PROXY_SERVER}")
    _configure_common_args(co)
    return Chromium(co)

def process_user(user):
    username = user.get('username')
    password = user.get('password')
    masked_u = mask_username(username)
    print(f"\n========== 开始处理: {masked_u} ==========")
    
    safe_user = re.sub(r'[^a-z0-9]', '_', username.lower())
    os.makedirs('screenshots', exist_ok=True)
    
    browser = None
    try:
        browser = create_browser()
        page = browser.latest_tab
        try:
            page.add_init_js(STEALTH_INIT_JS)
            print("[stealth] 已注入反自动化检测脚本")
        except Exception as e:
            print(f"[stealth] 注入失败(可忽略): {sanitize_log(e)}")
        login_url = "https://dashboard.katabump.com/auth/login"
        nav_success = False
        for attempt in range(1, 4):
            try:
                page.get(login_url, timeout=45)
                time.sleep(2)
                curr_url = page.url or ""
                curr_title = page.title or ""
                if curr_url.startswith("chrome-error://"):
                    print(f"[login] 尝试 {attempt}: 检测到内部网络错误页 ({curr_url})，5秒后重试...")
                    time.sleep(5)
                    continue
                if page.ele('css:input[type="email"]', timeout=3) or \
                   "Just a moment" in curr_title or \
                   page.ele('#challenge-running', timeout=2):
                    nav_success = True
                    break
                print(f"[login] 尝试 {attempt}: 页面未渲染关键元素 (title={curr_title!r})，5秒后重试...")
            except Exception as e:
                print(f"[login] 尝试 {attempt} 加载异常: {sanitize_log(e)}")
            time.sleep(5)

        if not nav_success:
            print("❌ 登录页面连续加载失败（可能代理或网络中断）")
            screenshot_path = f"screenshots/{safe_user}_nav_failed.png"
            try:
                page.get_screenshot(path=screenshot_path)
            except Exception:
                pass
            send_tg_message(f"⚠️ 处理未完成\n用户: {masked_u}\n原因: 登录页无法打开或网络中断", screenshot_path)
            record_result(username, 'failed', '登录页无法打开或网络中断')
            return False
        
        # 5秒盾前置检测
        print(f"[login] 进入登录页: title={page.title!r} url={page.url}")
        if "Just a moment" in page.title or page.ele('#challenge-running', timeout=2):
            print("检测到 Cloudflare 5秒前置盾，等待通过...")
            page.wait.ele_loaded('css:input[type="email"]', timeout=30)
            print("5秒前置盾已通过")
        else:
            print("[login] 无 5 秒前置盾（直接是登录表单或已进 Turnstile 阶段）")

        email_ele = page.ele('css:input[type="email"]')
        if email_ele:
            email_ele.input(username, clear=True)
            
        pwd_ele = page.ele('css:input[type="password"]')
        if pwd_ele:
            pwd_ele.input(password, clear=True)

        time.sleep(1)
        
        if page.ele("text:Troubleshoot", timeout=1):
            print("检测到 Troubleshoot 封禁页面！")
            screenshot_path = f"screenshots/{safe_user}_troubleshoot.png"
            page.get_screenshot(path=screenshot_path, full_page=True)
            send_tg_message(f"⚠️ 登录失败 (被CF彻底拦截)\n用户: {masked_u}", screenshot_path)
            record_result(username, 'failed', '登录被 Cloudflare 拦截')
            return False

        ts_passed = solve_turnstile(page, timeout_sec=25)
        if not ts_passed:
            print("⚠️ Turnstile 响应超时，强制尝试点击 Login...")

        login_btn = page.ele('css:button[id="submit"]')
        if login_btn:
            # 仅在字段为空时补填：该登录页对 clear=True 处理异常，重复填充会导致账号/密码翻倍
            cur_user = page.run_js("var e=document.querySelector('input[name=email]');return e?e.value:''") or ''
            if not cur_user.strip():
                user_input = page.ele('css:input[name="email"]')
                if user_input:
                    user_input.input(username, clear=True)

            cur_pwd = page.run_js("var e=document.querySelector('input[name=password]');return e?e.value:''") or ''
            if not cur_pwd:
                pwd_input = page.ele('css:input[name="password"]')
                if pwd_input:
                    pwd_input.input(password, clear=True)

            print("点击 Login 按钮...")
            login_btn.click()

        if page.ele("text:Please complete captcha", timeout=5):
            print("登录失败: 要求人机验证 (Please complete captcha)")
            screenshot_path = f"screenshots/{safe_user}_captcha_fail.png"
            page.get_screenshot(path=screenshot_path)
            send_tg_message(f"⚠️ 登录失败 (需过盾)\n用户: {masked_u}", screenshot_path)
            record_result(username, 'failed', '登录要求人机验证')
            return False

        if page.ele("text:These credentials do not match", timeout=2):
            print("登录失败: 密码或账号错误")
            send_tg_message(f"⚠️ 登录失败 (账号密码错误)\n用户: {masked_u}")
            record_result(username, 'failed', '账号或密码错误')
            return False
            
        print("成功发起登录，等待 'See' 按钮...")
        see_link = page.ele("text:See", timeout=20)
        if see_link:
            see_link.click()
        else:
            print("未找到 See 按钮，可能登录未成功。")
            screenshot_path = f"screenshots/{safe_user}_see_not_found.png"
            page.get_screenshot(path=screenshot_path)
            send_tg_message(f"⚠️ 处理未完成\n用户: {masked_u}\n原因: 未找到 See 链接", screenshot_path)
            record_result(username, 'failed', '登录未成功（未找到 See 按钮）')
            return False

        print("进入控制面板，寻找 Renew 按钮...")
        renew_btn = page.ele("text:Renew", timeout=10)
        if renew_btn:
            renew_btn.click()
            print("Renew 按钮已点击。等待模态框...")
        else:
            print("未找到 Renew 按钮，可能已无服务器。")
            send_tg_message(f"⚠️ 续期失败\n用户: {masked_u}\n原因: 未找到 Renew 按钮")
            record_result(username, 'failed', '未找到 Renew 按钮')
            return False

        # 未到续期时间检测（模态框内直接出现提示）
        not_due_el = page.ele("text:You can't renew your server yet", timeout=2)
        if not_due_el:
            raw = not_due_el.text or page_text(page)
            date_str = extract_renewal_date(raw)
            screenshot_path = f"screenshots/{safe_user}_skip.png"
            page.get_screenshot(path=screenshot_path)
            if date_str:
                date_str = normalize_renewal_date(date_str)
                print(f"执行查询成功 续期时间未到 具体续期执行时间为：{date_str}")
                send_tg_message(f"ℹ️ 续期时间未到\n用户: {masked_u}\n具体续期执行时间为：{date_str}", screenshot_path)
                record_result(username, 'not_due', date_str)
                return True
            print("❌ 检测到未到续期时间，但未能解析出具体执行时间")
            send_tg_message(f"❌ 续期状态异常\n用户: {masked_u}\n官方提示: {raw}\n（未解析到具体续期时间）", screenshot_path)
            record_result(username, 'failed', '未到续期时间但无法解析具体日期')
            return False

        # 处理弹窗内的 Altcha 验证
        handle_altcha(page)

        # 检查模态框内是否有 Turnstile 备选验证
        if page.ele('@name=cf-turnstile-response', timeout=2):
            solve_turnstile(page, timeout_sec=20)

        # 准确查找模态框内部的 Renew 确认提交按钮
        confirm_btn = None
        modal = page.ele('#renew-modal', timeout=3) or page.ele('css:.modal', timeout=1) or page.ele('css:[role="dialog"]', timeout=1)
        if modal:
            confirm_btn = (modal.ele('xpath:.//button[contains(., "Renew")]', timeout=2) 
                           or modal.ele('tag:button@type=submit', timeout=1)
                           or modal.ele('css:button.btn-primary', timeout=1))
        if not confirm_btn:
            confirm_btn = page.ele('xpath://button[contains(., "Renew")]', timeout=2)

        screenshot_path = f"screenshots/{safe_user}_before_confirm.png"
        page.get_screenshot(path=screenshot_path)
        
        print("点击 Renew 确认按钮...")
        # 1. 使用 JS 精准派发点击事件到弹窗内的 Renew 按钮
        click_res = page.run_js("""
            (() => {
                const modal = document.querySelector('#renew-modal') || document.querySelector('.modal') || document.querySelector('[role="dialog"]') || document.body;
                const buttons = Array.from(modal.querySelectorAll('button'));
                const renewBtn = buttons.find(b => b.textContent.trim().toLowerCase() === 'renew' || b.textContent.includes('Renew'));
                if (renewBtn) {
                    ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(evt => {
                        renewBtn.dispatchEvent(new MouseEvent(evt, { bubbles: true, cancelable: true, view: window }));
                    });
                    renewBtn.click();
                    return { success: true, text: renewBtn.textContent.trim(), tag: renewBtn.tagName };
                }
                const form = modal.querySelector('form');
                if (form) {
                    form.submit();
                    return { success: true, form_submitted: true };
                }
                return { success: false, reason: 'button_not_found' };
            })();
        """)
        print(f"Renew 按钮触发结果: {click_res}")

        # 2. 原生点击补充
        if confirm_btn:
            try:
                confirm_btn.click()
            except Exception:
                pass
        
        print("等待续期结果与页面状态更新...")
        # 轮询等待结果出现（典型 1-2 秒内返回），最坏预算与原固定 sleep(6)+检查相当
        captcha_err = None
        not_time = None
        not_time_text = ""
        for _ in range(6):
            captcha_err = page.ele("text:Please complete the captcha to continue", timeout=0.5)
            # 用页面文本子串匹配，避免 text: 精确匹配漏掉更长的提示语
            body_txt = (page_text(page) or "").lower()
            if "renew your server yet" in body_txt:
                not_time = True
                not_time_text = page_text(page)
            if captcha_err or not_time:
                break
            time.sleep(0.5)

        final_path = f"screenshots/{safe_user}_success.png"
        page.get_screenshot(path=final_path)

        if captcha_err:
            print("⚠️ 确认时遭遇 Captcha 错误。")
            send_tg_message(f"⚠️ 续期失败\n用户: {masked_u}\n原因: 确认阶段提示 Captcha 错误", final_path)
            record_result(username, 'failed', '确认阶段提示 Captcha 错误')
            return False

        if not_time:
            # 点击确认后仍提示未到续期时间：按"未到续期时间"分支处理
            date_str = extract_renewal_date(not_time_text)
            if date_str:
                date_str = normalize_renewal_date(date_str)
                print(f"执行查询成功 续期时间未到 具体续期执行时间为：{date_str}")
                send_tg_message(f"ℹ️ 续期时间未到\n用户: {masked_u}\n具体续期执行时间为：{date_str}", final_path)
                record_result(username, 'not_due', date_str)
                return True
            print("❌ 检测到未到续期时间，但未能解析出具体执行时间")
            send_tg_message(f"❌ 续期状态异常\n用户: {masked_u}\n官方提示: {not_time_text}\n（未解析到具体续期时间）", final_path)
            record_result(username, 'failed', '未到续期时间但无法解析具体日期')
            return False

        # 续期成功：提取下次续期时间并截图
        next_date = extract_renewal_date(page_text(page))
        if next_date:
            next_date = normalize_renewal_date(next_date)
            print(f"✅ 续期成功，下次续期的时间为：{next_date}")
            send_tg_message(f"✅ 续期成功\n用户: {masked_u}\n下次续期的时间为：{next_date}", final_path)
        else:
            print("✅ 续期成功（未查询到具体下次续期时间）")
            send_tg_message(f"✅ 续期成功\n用户: {masked_u}\n（未查询到具体下次续期时间）", final_path)
        record_result(username, 'renewed', next_date or '')
        return True
            
    except Exception as e:
        safe_e = sanitize_log(e)
        print(f"发生异常: {safe_e}")
        screenshot_path = f"screenshots/{safe_user}_error.png"
        try:
            if browser:
                browser.latest_tab.get_screenshot(path=screenshot_path)
        except:
            pass
        send_tg_message(f"❌ 运行异常\n用户: {masked_u}\n原因: {safe_e}", screenshot_path)
        record_result(username, 'failed', safe_e)
        return False
    finally:
        if browser:
            try:
                browser.quit()
            except:
                pass

def main():
    users_json = os.environ.get('USERS_JSON', '[]')
    try:
        users = json.loads(users_json)
    except:
        users = []

    def emit_summary(status, skipped=0, note=''):
        renewed = [r for r in RUN_RESULTS if r['status'] == 'renewed']
        not_due = [r for r in RUN_RESULTS if r['status'] == 'not_due']
        failed = [r for r in RUN_RESULTS if r['status'] == 'failed']
        summary = {
            'status': status,
            'total': len(RUN_RESULTS),
            'renewed': len(renewed),
            'not_due': len(not_due),
            'failed': len(failed),
            'skipped': skipped,
            'note': note,
            'accounts': RUN_RESULTS
        }
        print("\nRENEW_RESULT_JSON=" + json.dumps(summary, ensure_ascii=False))

    if not users:
        print("⚠️ USERS_JSON 未提供或解析失败！")
        emit_summary('failed', note='USERS_JSON 未提供或解析失败')
        sys.exit(1)

    # 条目校验：缺 username/password 的记录会导致后续崩溃，直接跳过
    valid_users = []
    for idx, user in enumerate(users):
        if isinstance(user, dict) and user.get('username') and user.get('password'):
            valid_users.append(user)
        else:
            print(f"⚠️ 跳过无效条目 #{idx + 1}（缺少 username 或 password）")
    skipped = len(users) - len(valid_users)
    if skipped:
        print(f"共跳过 {skipped}/{len(users)} 条无效条目")
    if not valid_users:
        print("⚠️ USERS_JSON 中没有有效条目！")
        emit_summary('failed', skipped=skipped, note='USERS_JSON 中没有有效条目')
        sys.exit(1)
    users = valid_users

    # 去重：同一邮箱只处理一次（忽略大小写与首尾空白）
    seen = set()
    unique_users = []
    for user in valid_users:
        key = user['username'].strip().lower()
        if key in seen:
            print(f"⚠️ 跳过重复账号: {mask_username(user['username'])}")
            continue
        seen.add(key)
        unique_users.append(user)
    dup = len(valid_users) - len(unique_users)
    if dup:
        print(f"共跳过 {dup} 个重复账号")
    users = unique_users

    for user in users:
        try:
            process_user(user)
        except Exception as e:
            safe_e = sanitize_log(e)
            print(f"单账号处理崩溃（已隔离，不影响后续账号）: {safe_e}")
            record_result(user.get('username'), 'failed', safe_e)
        time.sleep(0.5)

    renewed = [r for r in RUN_RESULTS if r['status'] == 'renewed']
    not_due = [r for r in RUN_RESULTS if r['status'] == 'not_due']
    failed = [r for r in RUN_RESULTS if r['status'] == 'failed']

    if failed and len(failed) == len(RUN_RESULTS):
        status = 'failed'
    elif failed:
        status = 'partial'
    elif renewed:
        status = 'renewed'
    elif not_due:
        status = 'not_due'
    else:
        status = 'failed'
    emit_summary(status, skipped=skipped)

    if status == 'failed':
        print("\n❌ 所有账号续期均失败，退出代码 1")
        sys.exit(1)
    elif status == 'partial':
        print(f"\n⚠️ 部分账号续期失败: {', '.join(r['user'] for r in failed)}")
        sys.exit(1)
    elif status == 'not_due':
        for r in not_due:
            print(f"ℹ️ {r['user']} 未到续期时间，下次续期时间：{r['detail']}")
        print("\nℹ️ 所有账号均未到续期时间，本次无需续期")
    else:
        for r in renewed:
            extra = f"，下次续期时间：{r['detail']}" if r['detail'] else ""
            print(f"✅ {r['user']} 续期成功{extra}")
        print("\n✅ 续期完成")

if __name__ == "__main__":
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and os.environ.get("SCHEDULE_DELAY_HANDLED") != "1":
        delay = random.randint(0, 10 * 60)
        print(f"[Anti-Detection] Scheduled run: 延迟 {delay} 秒...")
        time.sleep(delay)

    main()
