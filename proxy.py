"""
京小记 代理服务
- 转发 AI 请求到内网 LLM
- 存取用户笔记数据（按 ERP 隔离）
- 后台提醒线程：到期前 5 分钟弹 macOS 系统通知

运行方式：python proxy.py
"""
import json, os, re, subprocess, threading, time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs
from datetime import datetime

LLM_URL  = "http://llm-gw.jd.local/v1/chat/completions"
API_KEY  = "223f8be359f04f67964f07f0f9fc44aa"
PORT     = 5766
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
HTML_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "京小记_iOS极简高级版_优化版.html")
REMINDED_FILE = os.path.join(DATA_DIR, "_reminded.json")

os.makedirs(DATA_DIR, exist_ok=True)

def safe_erp(erp):
    return re.sub(r'[^a-zA-Z0-9.\-_]', '', erp or '')[:64]

def data_path(erp):
    return os.path.join(DATA_DIR, f"{safe_erp(erp)}.json")

# ── 提醒状态持久化 ─────────────────────────────────────────────
def load_reminded():
    try:
        with open(REMINDED_FILE, 'r') as f:
            return set(json.load(f))
    except Exception:
        return set()

def save_reminded(reminded_set):
    try:
        with open(REMINDED_FILE, 'w') as f:
            json.dump(list(reminded_set), f)
    except Exception:
        pass

_reminded_ids = load_reminded()
_snoozed = {}      # note_id -> snooze-until timestamp
_remind_lock = threading.Lock()

# ── macOS 系统通知 ─────────────────────────────────────────────
def _send_macos_dialog(note, mins_left):
    """
    在独立线程中弹出 macOS 对话框（非阻塞主线程）。
    用户点击「📋 打开京小记」时，自动在浏览器中打开应用。
    """
    title_text = (note.get('title') or note.get('content', '')[:30]).replace('"', '\\"')
    due_date   = note.get('dueDate', '')
    due_time   = note.get('dueTime', '')
    prio_map   = {'high': '🔴 高优先级', 'mid': '🟡 中优先级', 'low': '🟢 低优先级'}
    prio_str   = prio_map.get(note.get('prio', ''), '')
    project    = note.get('project', '')
    project_str = f'【{project}】' if project else ''

    time_str = '⚡ 现在到期！' if mins_left <= 0 else f'还有 {mins_left} 分钟到期'

    msg = f'{time_str}\\n{prio_str} {project_str}\\n📅 {due_date} {due_time} 截止'

    script = f'''
set btnResult to button returned of (display dialog "{msg}" ¬
    with title "⏰ 京小记·待办提醒：{title_text}" ¬
    buttons {{"💤 推迟10分钟", "📋 打开京小记"}} ¬
    default button "📋 打开京小记" ¬
    with icon caution ¬
    giving up after 120)
btnResult
'''
    try:
        result = subprocess.run(
            ['osascript', '-e', script],
            capture_output=True, text=True, timeout=125
        )
        clicked = result.stdout.strip()
        note_id = note.get('id', '')

        if '打开京小记' in clicked:
            note_id = note.get('id', '')
            subprocess.Popen(['open', f'http://localhost:{PORT}/#note-{note_id}'])

        elif '推迟' in clicked:
            with _remind_lock:
                _snoozed[note_id] = time.time() + 10 * 60
                # 从已提醒集合中移除，让推迟后重新触发
                _reminded_ids.discard(note_id)
                save_reminded(_reminded_ids)
            print(f'[提醒] 用户已推迟 10 分钟：{title_text}')

    except subprocess.TimeoutExpired:
        pass
    except Exception as e:
        print(f'[提醒] osascript 错误：{e}')


def _notify(note, mins_left):
    """触发提醒：标记 ID + 启动对话框线程"""
    note_id = note.get('id', '')
    with _remind_lock:
        _reminded_ids.add(note_id)
        save_reminded(_reminded_ids)

    title_text = note.get('title') or note.get('content', '')[:30]
    print(f'[提醒] 触发提醒 → 「{title_text}」 {note.get("dueDate")} {note.get("dueTime")}')

    t = threading.Thread(target=_send_macos_dialog, args=(note, mins_left), daemon=True)
    t.start()


# ── 后台提醒轮询线程 ───────────────────────────────────────────
def _reminder_loop():
    print('[提醒] 后台提醒服务已启动（每 30 秒扫描一次）')
    while True:
        try:
            _check_reminders()
        except Exception as e:
            print(f'[提醒] 扫描出错：{e}')
        time.sleep(30)


def _check_reminders():
    now = time.time()
    FIVE_MIN = 5 * 60  # 秒
    WINDOW   = 6 * 60  # 触发窗口：到期前 6 分钟 ~ 到期后 1 分钟

    # 扫描所有用户数据文件
    for fname in os.listdir(DATA_DIR):
        if not fname.endswith('.json') or fname.startswith('_'):
            continue
        try:
            with open(os.path.join(DATA_DIR, fname), 'r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception:
            continue

        notes = data.get('notes', [])
        for note in notes:
            if note.get('done'):
                continue
            if not note.get('dueDate') or not note.get('dueTime'):
                continue

            note_id = note.get('id', '')

            with _remind_lock:
                already_reminded = note_id in _reminded_ids
                snoozed_until = _snoozed.get(note_id, 0)

            if already_reminded:
                continue
            if now < snoozed_until:
                continue

            try:
                due_dt = datetime.fromisoformat(f"{note['dueDate']}T{note['dueTime']}")
                due_ts = due_dt.timestamp()
            except Exception:
                continue

            diff = due_ts - now  # 正数 = 未来，负数 = 已过期
            mins_left = int(diff / 60)

            if diff <= FIVE_MIN + 60 and diff >= -60:
                _notify(note, mins_left)
                break  # 每次扫描每个用户只弹一条，避免多条同时打扰


# ── HTTP 处理器 ────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip('/')

        # 根路径 / 或 /#remind → 直接提供 HTML 文件
        if parsed.path == '/' or parsed.path == '':
            if os.path.exists(HTML_FILE):
                with open(HTML_FILE, 'rb') as f:
                    content = f.read()
                self.send_response(200)
                self._cors()
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            else:
                self._reply(404, {'error': 'HTML file not found'})
            return

        if path != '/notes':
            self._reply(404, {'error': 'not found'})
            return

        erp = parse_qs(parsed.query).get('erp', [''])[0]
        if not safe_erp(erp):
            self._reply(400, {'error': 'missing erp'})
            return
        fp = data_path(erp)
        if os.path.exists(fp):
            with open(fp, 'r', encoding='utf-8') as f:
                raw = f.read()
            self.send_response(200)
            self._cors()
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(raw.encode())
        else:
            self._reply(200, {'notes': [], 'trash': []})

    def do_POST(self):
        length  = int(self.headers.get('Content-Length', 0))
        body    = self.rfile.read(length)
        parsed  = urlparse(self.path)

        if parsed.path == '/notes':
            erp = parse_qs(parsed.query).get('erp', [''])[0]
            if not safe_erp(erp):
                self._reply(400, {'error': 'missing erp'})
                return
            try:
                data = json.loads(body)
                with open(data_path(erp), 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False)
                self._reply(200, {'ok': True})
            except Exception as e:
                self._reply(500, {'error': str(e)})
            return

        # 默认：转发到 LLM
        req = urllib.request.Request(
            LLM_URL, data=body,
            headers={'Content-Type': 'application/json',
                     'Authorization': f'Bearer {API_KEY}'},
            method='POST'
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            self.send_response(200)
            self._cors()
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self._reply(502, {'error': str(e)})

    def _reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors()
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(body)

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, Authorization')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

    def log_message(self, fmt, *args):
        pass  # 静默 HTTP 日志，只打印提醒日志


if __name__ == '__main__':
    # 启动后台提醒线程
    t = threading.Thread(target=_reminder_loop, daemon=True)
    t.start()

    print(f'✅ 京小记代理已启动：http://localhost:{PORT}')
    print(f'   直接在浏览器打开 → http://localhost:{PORT}')
    print(f'   笔记数据目录：{DATA_DIR}')
    print(f'   ⏰ 待办提醒服务：已开启（到期前 5 分钟弹窗）')
    print('   保持此窗口开着，按 Ctrl+C 停止')
    HTTPServer(('0.0.0.0', PORT), Handler).serve_forever()
