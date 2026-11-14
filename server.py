# -*- coding: utf-8 -*-
"""
Day 14 · 项目 2 v0.1 —— 工程号 60 秒脚本生成器
主流程只有一条：输入（资料片段 + 现场三问）-> 处理 -> 输出（5 条脚本 + 发布顺序）

处理是三段流水线（这是今天最重要的架构决定）：
  第 1 段  一次小调用：判断素材 + 规划 5 个不重复的角度
  第 2 段  5 个角度并行，每个角度单独一次小调用写一条脚本
  第 3 段  一次小调用：按前 3 秒留人能力排发布顺序

为什么拆：一次调用写 5 条，输出太长，JSON 偶尔写坏；拆开后每条输出很小，
几乎不会坏；并行之后总耗时反而更短。坏一条只丢一条，不再全盘失败。

跑法：
  1) 在这个文件夹的地址栏输入 cmd 回车
  2) python server.py
  3) 浏览器自动打开 http://127.0.0.1:8040

只依赖 Python 自带库；读 PDF 需要 pypdf（pip install pypdf），没装不影响生成，
只是上传 PDF 那一步会提示你装。
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------- 上线三件事（Day 17）
# 一、监听地址：本地跑只绑 127.0.0.1（同网段的人敲地址也进不来）；
#     上线必须绑 0.0.0.0，容器外面的反向代理才连得进来。靠 PORT 是否存在自动切。
PORT = int(os.environ.get("PORT", "8040"))
HOST = os.environ.get("HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")

# 二、配置项：凡是「这台机器和那台机器不一样」的东西，都不许写死。密钥是第一个。
API_URL = "https://api.deepseek.com/chat/completions"
MODEL = os.environ.get("DAY14_MODEL", "deepseek-flash")

# ---------------------------------------------------------------- 成本（Day 18）
# 单价来自 DeepSeek 官方价目页（2026-11 抓取，单位：美元 / 100 万 token）。
# 注意：价格是会变的，所以做成常量 + 环境变量可覆盖，而不是散在代码里算。
PRICE_HIT = float(os.environ.get("DAY14_PRICE_HIT", "0.003"))    # 输入·缓存命中（闲时）
PRICE_MISS = float(os.environ.get("DAY14_PRICE_MISS", "0.15"))   # 输入·缓存未命中（闲时）
PRICE_OUT = float(os.environ.get("DAY14_PRICE_OUT", "0.6"))      # 输出（闲时）
USD_CNY = float(os.environ.get("DAY14_USD_CNY", "7.1"))
PEAK_MULT = 2.0          # 高峰价 = 闲时价 × 2（官方规则）


def is_peak(ts=None):
    """高峰时段：UTC 01:00-04:00、06:00-10:00，周一到周五。其余（含周末）都算闲时。"""
    dt = datetime.utcfromtimestamp(ts if ts else time.time())
    if dt.weekday() >= 5:
        return False
    h = dt.hour
    return (1 <= h < 4) or (6 <= h < 10)


def cost_of(usage, ts=None):
    """把一次生成的 token 用量换算成钱。缓存命中比未命中便宜 50 倍，所以要分开算。"""
    hit = int(usage.get("prompt_cache_hit_tokens", 0) or 0)
    miss = int(usage.get("prompt_cache_miss_tokens", 0) or 0)
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    out = int(usage.get("completion_tokens", 0) or 0)
    if not miss and prompt:
        miss = max(prompt - hit, 0)
    peak = is_peak(ts)
    m = PEAK_MULT if peak else 1.0
    usd = (hit / 1e6 * PRICE_HIT * m
           + miss / 1e6 * PRICE_MISS * m
           + out / 1e6 * PRICE_OUT * m)
    return {
        "usd": round(usd, 5),
        "cny": round(usd * USD_CNY, 4),
        "peak": peak,
        "hit": hit,
        "miss": miss,
        "out": out,
    }


# 输入长度上限：不是刁难用户，是给钱袋子装个闸。
# 资料 12000 字 ≈ 一万多 token，再长就只是烧钱，模型也不会因此写得更好。
MAX_INPUT = {"material": 12000, "scene": 500, "numbers": 500, "jargon": 500}
INPUT_LABEL = {"material": "资料片段", "scene": "现场画面", "numbers": "具体数字", "jargon": "行内话"}

# 三、日志：出问题以后，你唯一能看的现场。云上看不到黑窗口，所以同时写文件。


def _load_key():
    """密钥两个来源，按优先级取：
    1) 环境变量 DEEPSEEK_API_KEY（本地用，进了云就没了）
    2) 同目录 key.txt（云上读不到你 Windows 的 setx 变量，靠这个兜底）
    这是 Day 17 的核心：配置要能从「外部」注入，而不是钉在代码里。"""
    k = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if k:
        return k, "环境变量"
    fp = os.path.join(HERE, "key.txt")
    if os.path.exists(fp):
        try:
            with open(fp, "r", encoding="utf-8-sig") as f:
                v = f.read().strip()
            if v:
                return v, "key.txt"
        except OSError:
            pass
    return "", ""


KEY, KEY_SRC = _load_key()

OUT_DIR = os.path.join(HERE, "输出记录")
DB_PATH = os.path.join(HERE, "app.db")
LOG_PATH = os.path.join(HERE, "server.log")

VERSION = "v2.2-打磨"
BOOT = time.time()
DAILY_CAP = int(os.environ.get("DAY14_DAILY_CAP", "10"))   # 每人每天最多生成几次，防链接被转发后额度被刷
LAST_ERROR = {"msg": "", "ts": 0.0}


def log(tag, msg):
    """一行一条，带时间。云平台抓的就是这个 stdout。"""
    line = "%s [%s] %s" % (datetime.now().strftime("%m-%d %H:%M:%S"), tag, msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass

# ---------------------------------------------------------------- 登录与权限（Day 16）
# 两件事必须分开，代码里也分两层：
#   认证 authentication：你是谁。邮箱 + 密码 -> 校验 -> 发一个随机 token 塞进 Cookie。
#   授权 authorization：你能看什么。每个请求拿 token 换 user_id，所有读写都带上它。
# 数据隔离不靠界面隐藏，靠「服务端每次查询都带 user_id」：前端藏起来的东西，
# 直接敲地址栏就能拿到，那叫假装隔离。
PWD_ITER = 200_000          # 密码哈希迭代次数，抬高撞库成本
SESSION_DAYS = 30           # 登录有效期
FAIL_WINDOW = 600           # 密码试错统计窗口（秒）
FAIL_MAX = 8                # 窗口内最多错几次

FAILED = {}                 # {email: [时间戳...]}，进程内记，重启清零


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            nickname TEXT NOT NULL,
            pwd TEXT NOT NULL,
            created REAL NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS sessions(
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created REAL NOT NULL,
            last REAL NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)")
        # Day 17：每次生成都记一笔。两个用处——给「每人每天上限」计数，和算这个月花了多少钱。
        conn.execute("""CREATE TABLE IF NOT EXISTS gen_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            ts REAL NOT NULL,
            ok INTEGER NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_gen_user ON gen_log(user_id, ts)")
        # Day 17 晚上：异步任务的账本。body 也存进表里，进程重启了任务照样能查。
        conn.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            state TEXT NOT NULL,
            result TEXT,
            body TEXT NOT NULL,
            created REAL NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id, created)")


def gen_count_today(uid):
    """当天 0 点起这个账号生成过几次。按服务器本地日期算。"""
    lt = time.localtime()
    start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    with db() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM gen_log WHERE user_id=? AND ts>=?",
                           (uid, start)).fetchone()
    return row["c"] if row else 0


def gen_mark(uid, ok):
    with db() as conn:
        conn.execute("INSERT INTO gen_log(user_id, ts, ok) VALUES(?,?,?)",
                     (uid, time.time(), 1 if ok else 0))


# ---------------------------------------------------------------- 异步任务（Day 17 晚上补的课）
# 教训一：云平台的中间层会掐断「跑得太久」的请求。本机直连 43-69 秒能跑完的生成，
# 从浏览器走公网进来就被掐成一页 HTML 错误页，前端拿到的不是 JSON 而是一张网页。
# 解法是行业标准的「异步任务」：提交（<1 秒）和拿结果（轮询）拆成两个短请求。
# 教训二：任务状态不能放内存。云端进程会被重启（发布后、空闲回收），内存一丢任务就没了。
# 所以任务连同请求体一起写进 app.db 的 jobs 表，重启照样查得到。
JOB_STUCK_SECS = 600       # running 超过 10 分钟 = 进程中途死过，判失败

# 启动时把上一次进程没跑完的任务标记为失败，别让用户对着 running 干等
def _fail_stale_jobs():
    with db() as conn:
        conn.execute("UPDATE jobs SET state='error', result=? WHERE state='running'",
                     (json.dumps({"ok": False, "error": "服务中途重启过，这个任务没跑完。重新提交一次。"},
                                 ensure_ascii=False),))


def _purge_jobs():
    """一小时前的旧任务直接删。表不收拾会越积越大。"""
    with db() as conn:
        conn.execute("DELETE FROM jobs WHERE created < ?", (time.time() - 3600,))


def _jobs_count():
    try:
        with db() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM jobs").fetchone()
        return row["c"]
    except Exception as e:
        return "查不动:%r" % e


def _run_job(job_id):
    """在后台线程里真正调模型。成败都写回 jobs 表，前端轮询时取走。"""
    with db() as conn:
        row = conn.execute("SELECT user_id, body FROM jobs WHERE id=?", (job_id,)).fetchone()
        uid = row["user_id"]
        user_row = conn.execute("SELECT id, nickname, email FROM users WHERE id=?", (uid,)).fetchone()
    user = {"id": user_row["id"], "nickname": user_row["nickname"], "email": user_row["email"]}
    body = json.loads(row["body"] or "{}")
    try:
        res = generate(body, user)
        gen_mark(uid, True)
        with db() as conn:
            conn.execute("UPDATE jobs SET state='done', result=? WHERE id=?",
                         (json.dumps(res, ensure_ascii=False), job_id))
        log("生成", "job=%s user=%s 成功" % (job_id, uid))
    except (ValueError, RuntimeError) as e:
        gen_mark(uid, False)
        with db() as conn:
            conn.execute("UPDATE jobs SET state='error', result=? WHERE id=?",
                         (json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False), job_id))
        log("生成", "job=%s user=%s 失败：%s" % (job_id, uid, str(e)[:120]))
    except Exception as e:
        gen_mark(uid, False)
        with db() as conn:
            conn.execute("UPDATE jobs SET state='error', result=? WHERE id=?",
                         (json.dumps({"ok": False, "error": "程序内部出错：%r" % e}, ensure_ascii=False), job_id))
        log("异常", "job=%s user=%s %r" % (job_id, uid, e))


def hash_password(pwd):
    """密码永远不存明文。存的是「盐 + 哈希」，且不可逆。
    pbkdf2_sha256$迭代次数$盐$哈希 —— 自带参数，以后提高迭代次数老用户也验得过。"""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt, PWD_ITER)
    return "pbkdf2_sha256$%d$%s$%s" % (PWD_ITER, salt.hex(), dk.hex())


def verify_password(pwd, stored):
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
        # compare_digest：按位比较不提前返回，防「按响应时间猜密码」
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def norm_email(s):
    return (s or "").strip().lower()


def user_dir(uid):
    """每个用户一个文件夹：输出记录/u<id>。隔离在最底层靠目录边界，不靠 WHERE。"""
    d = os.path.join(OUT_DIR, "u%d" % uid)
    os.makedirs(d, exist_ok=True)
    return d


def claim_legacy(uid):
    """v1 的老记录都在 输出记录 根目录下。第一个注册的人把它们的归属领走，
    否则老数据会变成没人看得见的孤儿。只搬一次，之后根目录不再被读取。"""
    moved = 0
    try:
        names = os.listdir(OUT_DIR)
    except OSError:
        return 0
    for n in names:
        if not n.endswith(".md"):
            continue
        src = os.path.join(OUT_DIR, n)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(user_dir(uid), n)
        try:
            os.replace(src, dst)
            moved += 1
        except OSError:
            pass
    return moved


def create_session(uid):
    token = secrets.token_urlsafe(32)
    now = time.time()
    with db() as conn:
        conn.execute("INSERT INTO sessions(token, user_id, created, last) VALUES(?,?,?,?)",
                     (token, uid, now, now))
    return token


def session_user(token):
    if not token:
        return None
    with db() as conn:
        row = conn.execute(
            "SELECT u.id, u.email, u.nickname, s.created FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token = ?", (token,)).fetchone()
        if not row:
            return None
        if time.time() - row["created"] > SESSION_DAYS * 86400:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            return None
        conn.execute("UPDATE sessions SET last = ? WHERE token = ?", (time.time(), token))
    return {"id": row["id"], "email": row["email"], "nickname": row["nickname"]}


def too_many_fails(email):
    now = time.time()
    hits = [t for t in FAILED.get(email, []) if now - t < FAIL_WINDOW]
    FAILED[email] = hits
    return len(hits) >= FAIL_MAX


def note_fail(email):
    FAILED.setdefault(email, []).append(time.time())

# ---------------------------------------------------------------- 提示词
# 这一段就是 Day 13 说的护城河：行业规则写在代码里，不在模型里。
SYSTEM_PROMPT = """你是一个在幕墙与钢结构行业干了 25 年的现场工程师，同时运营一个建筑工程类抖音号。
你的观众是施工员、项目经理、材料商、甲方现场代表。视频形态：1 分钟，口播或实拍加字幕。

你写脚本的硬规矩：

1. 起点必须是「一个反常的具体事实」，不是背景介绍。
   论文从参数讲起，抖音要从「这东西怎么可能装上去」讲起。
   反例：「今天我们来聊聊超高层幕墙的施工难点」——这是播报，没人看。
   正例：「一块玻璃 10 米 7 长、2 吨 4 重，要吊到 11 米高的门头，误差不能超过 3 毫米。」

2. 钩子必须带具体物件、具体数字或具体冲突。禁用「很多人不知道」「今天聊聊」「建议收藏」。

3. 数字只有一个来源：素材原文，或用户给的三条现场细节。除此之外一个都不许编——
   包括层数、面积、金额、工期、实测值、胶缝实测宽度。素材没给项目规模，就干脆不提规模，只讲工序。
   严禁写「一个 30 层的项目」这种替别人安规模的话（素材是 18 层就只能是 18 层，没写就不提）；
   严禁写「实测一边 12 一边 18」这类没有来源的实测值。
   判断标准：这句话被同行追问「哪个项目、哪张单子」时你答不上来，就删掉。

4. 术语保留，但第一次出现必须跟一句人话解释。
   例：SGP 夹胶 = 中间那层胶片，玻璃碎了不飞溅。

5. 行业口径不能错。验收说「主控项目 / 一般项目 / 实测实量 / 隐蔽验收」，
   不说「质检合格」这种含糊词。说「焊缝一级探伤」，不说「焊得很好」。

6. 观众是同行，不要科普常识。要讲的是「知道的人不多、但现场真会踩」的那一层。

7. 每条脚本必须能在一分钟内念完：正文每段 50-80 字，全篇不超过 260 字。

8. 正文第一段不许照念规格串。「10+2.28SGP+10+2.28SGP+10」这种写法念出来没人听得懂，
   要说「五层玻璃夹两层胶片」。参数留给字幕，口播只讲人话。

9. 所有文字里不许出现英文双引号 "，需要引号一律用「」。这是技术限制，不是风格问题。

10. 字幕、封面、互动句里的数字，同样受第 3 条约束。字幕是最容易露馅的地方：
    观众会把字幕上的数字抄下来核对，正文里含糊过去的，字幕上一写就实了。
"""

ANALYZE_FORMAT = """严格按下面的行格式输出。不要 JSON，不要 markdown，不要代码块，不要任何解释：

结论: 适合 或 勉强 或 不适合
理由: 一句话，说清这个素材值不值得做 60 秒视频；不适合就直说缺什么
建议结构: 适合就给结构建议；不适合就给替代方向
分线: 【必填，硬格式】这 5 条按主线对象分组，格式「线名=序号,序号 | 线名=序号,序号」，序号按上面角度的真实序号填（不一定连续）。例如「底板浇筑=1,4 | 透水地坪=2,3,5」。若 5 条全同一对象写「统一=1,2,3,4,5」。不填这行，生成阶段就少一道分组约束。
角度1: 切入角度（6-12字）｜这条讲什么，15 字以内
角度2: 切入角度（6-12字）｜这条讲什么，15 字以内
角度3: 切入角度（6-12字）｜这条讲什么，15 字以内
角度4: 切入角度（6-12字）｜这条讲什么，15 字以内
角度5: 切入角度（6-12字）｜这条讲什么，15 字以内

规矩：
1. 五个角度必须互不重复——不能同一个点换措辞。每条只咬死一个工序卡点或一个反常事实，尽量覆盖素材里不同的点。
2. 每个角度必须锁定单一主线对象（例如只讲底板浇筑，或只讲透水地坪），绝不把两个不同对象、两条不同工序线的内容揉进同一个角度。
3. 如果素材和现场细节分属不同对象（例如素材讲透水地坪、现场三问填了底板浇筑），那就按对象把角度分开：每条角度只服务一个对象，别试图一条讲完两边。分线那行如实反映这种分组。"""

# 为什么这两个不用 JSON：输出是「一条长中文 + 固定几个字段」，模型偶尔会在句子里
# 甩一个英文双引号，JSON 就整段废掉。行式标记格式没有嵌套、没有转义，坏不了。
WRITE_FORMAT = """严格按下面的行格式输出。不要 JSON，不要 markdown，不要代码块，不要任何解释：

序号: 1
角度: 按题目给的角度原样填
钩子1: 15-25 字
钩子2: 换一个切入角度的 15-25 字
钩子3: 再换一个角度的 15-25 字
段1: 50-80 字
段2: 50-80 字
段3: 50-80 字
互动: 结尾一句，引同行留言，别用「你怎么看」这种空问
封面1: 不超过 8 字
封面2: 不超过 8 字
方式: 实物特写 或 手部操作+字幕 或 现场画面+旁白
拍什么: 具体到拍哪个部位、怎么运镜
镜头时长: 例如 3秒 / 8秒
字幕: 这一镜要打的字幕原文
时长: 例如 58秒

规矩：每行一个字段，行首必须是上面这些字段名加冒号；正文里不许换行；不许加序号以外的数字编号。
额外硬规矩一：每条脚本只能锁定一个主线对象（例如底板浇筑 或 透水地坪），从头到尾只讲这一个，绝对不许把另一条线的工序、对象、数字插进来。跨线混讲会毁掉视频主线，是硬伤。
额外硬规矩二：镜头时长的各个数加起来必须接近「时长」，误差不超过 3 秒。写 58 秒就要配够 58 秒的镜头（例如 8秒 / 10秒 / 12秒 / 10秒 / 9秒 / 9秒），不许只写两三个镜头交差。
额外硬规矩三：同一个量的口径全篇统一。钩子、正文、封面对句、字幕里说到同一个数字，只能用一种写法（要么都给单值，要么都给同一个区间），不许钩子说「两成」而正文说「两成到五成」。"""

RANK_FORMAT = """按「前 3 秒留人能力」从强到弱排序，每条单独一行，格式必须是：
1. 序号3 先发：具体理由
2. 序号1 其次：具体理由
……五条排完

理由要具体（谁会停下来看、为什么想站队），不许写「因为更好」。不要 JSON，不要任何解释。"""


def build_user_prompt(material, scene, numbers, jargon, vtype):
    parts = ["【资料片段】", material.strip() or "（用户没提供资料，只能靠现场细节写）", ""]
    parts.append("【现场细节】")
    parts.append("我亲眼见过的画面：" + (scene.strip() or "（未填）"))
    parts.append("一个具体数字/尺寸：" + (numbers.strip() or "（未填）"))
    parts.append("一句行内人才说的话：" + (jargon.strip() or "（未填）"))
    parts.append("")
    parts.append("【视频类型】" + vtype)
    parts.append("")
    parts.append("按技术讲解的结构来：钩子 -> 问题 -> 原理 -> 结论。")
    parts.append("素材里没有的数字不许编。三个现场细节要尽量用进脚本，那是这个号唯一别人抄不走的东西。")
    return "\n".join(parts)


def write_one_prompt(base_user, angle, all_angles, line_map="", struct_hint=""):
    lst = "\n".join("%s. %s（%s）" % (a.get("序号", "?"), a.get("角度", ""), a.get("一句话", ""))
                    for a in all_angles)
    my_line = angle.get("线", "")
    constraint = ""
    if line_map:
        constraint = "\n\n【分线约束】本批 5 条按主线对象分组：%s。\n" % line_map
        if my_line:
            constraint += ("你这条是「%s」，属于【%s】线。硬规矩：整条脚本（钩子/正文/字幕/封面/互动句）"
                          "只能围绕【%s】这一个对象展开，绝对不许出现另一条线的工序、对象或数字。"
                          "另一条线的内容由它该在的那几条负责，别替它们讲。\n" % (
                              angle.get("序号"), my_line, my_line))
        else:
            constraint += "你这条没有明确的线归属，默认只讲一个对象，不许把两条线的内容混进一条。\n"
    elif struct_hint:
        constraint = ("\n\n【结构硬约束】本批整体结构建议（你必须严格遵守）：%s。"
                      "每条脚本只能锁定一个主线对象，绝对不许把两条线的内容揉进同一条——"
                      "例如讲底板的从头到尾只讲底板，讲透水地坪的只讲透水地坪，互相之间不串、不拿对方当对照。"
                      "跨线混讲是这版最致命的硬伤，宁可少讲一个对象也别混。\n" % struct_hint)
    return (base_user + "\n\n【任务】下面是这次要出的 5 个角度，全部列出是防止你写到别的条上：\n"
            + lst + constraint +
            "\n\n你只写第 %s 条：「%s」。标题（角度）原样用，别改。" % (
                angle.get("序号", "?"), angle.get("角度", "")))


# ---------------------------------------------------------------- 调用模型
def call_model(messages, temperature=0.75, max_tokens=3000, timeout=300):
    # 注意：这里故意不传 response_format=json_object。
    # 一旦开了它，模型被强制输出 JSON，行式标记格式就永远对不上——
    # 这个坑在 Day 14 实测里踩过一次，记在这里。
    payload = {
        "model": MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + KEY,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(map_http_error(e.code, body))
    except urllib.error.URLError as e:
        raise RuntimeError("连不上模型服务（网络问题）：%s" % e.reason)

    return data["choices"][0]["message"]["content"], data.get("usage", {})


def map_http_error(code, body):
    if code == 401:
        return "密钥不对或已失效（401）。检查环境变量 DEEPSEEK_API_KEY，改完必须重开 cmd 再运行。"
    if code == 402:
        return "账户余额不足（402）。去服务商后台充值。"
    if code == 429:
        return "请求太频繁被限流（429）。等 30 秒再点一次。"
    if code == 400:
        return "请求格式被拒（400）。报错原文：%s" % body
    if 500 <= code < 600:
        return "模型服务自己出错了（%s）。等一会儿重试，不是你代码的问题。" % code
    return "调用失败（%s）：%s" % (code, body)


def extract_json(text):
    """模型偶尔会套一层 ```json，或者多一个尾逗号，这里兜一下。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    start, end = t.find("{"), t.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("返回里找不到 JSON")
    t = t[start:end + 1]
    t = t.replace("\u200b", "").replace("\r", "")
    t = re.sub(r",\s*([}\]])", r"\1", t)   # 去掉尾逗号
    return json.loads(t)


FIELD_MAP = {
    "序号": "序号", "角度": "角度", "标题": "角度",
    "钩子1": "钩子1", "钩子2": "钩子2", "钩子3": "钩子3",
    "钩子一": "钩子1", "钩子二": "钩子2", "钩子三": "钩子3",
    "钩子①": "钩子1", "钩子②": "钩子2", "钩子③": "钩子3",
    "段1": "段1", "段2": "段2", "段3": "段3",
    "正文1": "段1", "正文2": "段2", "正文3": "段3",
    "第一段": "段1", "第二段": "段2", "第三段": "段3",
    "互动": "互动", "互动句": "互动",
    "封面1": "封面1", "封面2": "封面2", "封面": "封面",
    "方式": "方式", "拍什么": "拍什么",
    "镜头时长": "镜头时长", "镜头": "镜头时长",
    "字幕": "字幕", "时长": "时长", "预估时长": "时长",
}


def parse_plan_text(text):
    """解析阶段 1 的行式输出 -> {"适配检查": {...}, "角度规划": [...]}"""
    t = text.replace("\r", "")
    t = re.sub(r"^```[a-zA-Z]*\s*", "", t.strip())
    t = re.sub(r"\s*```$", "", t)
    v = {}
    angles = []
    for raw in t.split("\n"):
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"^(结论|理由|建议结构|分线)\s*[:：]\s*(.*)$", line)
        if m:
            v[m.group(1)] = m.group(2).strip()
            continue
        m = re.match(r"^角度\s*\d\s*[:：]\s*(.+)$", line)
        if m:
            body = m.group(1).strip()
            if "｜" in body:
                name, desc = body.split("｜", 1)
            elif "|" in body:
                name, desc = body.split("|", 1)
            else:
                name, desc = body, ""
            angles.append({"角度": name.strip(), "一句话": desc.strip()})
    if len(angles) < 2:
        raise ValueError("角度没解析出来（只拿到 %d 条）" % len(angles))
    return {"适配检查": {"结论": v.get("结论", ""), "理由": v.get("理由", ""), "建议结构": v.get("建议结构", ""), "分线": v.get("分线", "")},
            "角度规划": angles}


def assign_lines(angles, line_text):
    """把「分线」约束映射到每条角度：给每个 angle 打上所属主线对象。"""
    if not line_text:
        return
    for group in re.split(r"[|｜]", line_text):
        if "=" not in group:
            continue
        name, nums = group.split("=", 1)
        name = name.strip()
        for nx in re.findall(r"\d+", nums):
            try:
                idx = int(nx)
            except ValueError:
                continue
            for a in angles:
                if a.get("序号") == idx:
                    a["线"] = name


def script_text(s):
    """把一条脚本的文本字段拼起来，用于内容推断。"""
    parts = [s.get("角度", "")]
    parts += list(s.get("钩子", []))
    parts += list(s.get("正文", []))
    parts.append(s.get("互动句", ""))
    parts += list(s.get("封面对句", []) or [])
    sp = s.get("拍摄方案", {}) or {}
    parts.append(sp.get("字幕", ""))
    return "\n".join(p for p in parts if p)


def infer_line(text):
    """按内容推断一条脚本的主线对象，仅用于展示/回看标签（不约束生成）。"""
    t = text or ""
    if re.search(r"底板|泵车|抗渗|大体积|浇筑带|初凝", t):
        return "底板浇筑"
    if re.search(r"透水|盲管|摊铺|养护|泛碱|孔隙|压实|骨料|配合比|排水|S1|抑碱|振捣", t):
        return "透水地坪"
    return ""


def fix_shot_time(value, total_text):
    """镜头时长兜底：模型偶尔会把整条视频的时长（58 秒）填到单个镜头上，
    也偶尔给出 20 秒以上的单镜。这两种都拍不出来，这里改掉。"""
    total = 0
    m = re.search(r"(\d+)\s*秒", total_text or "")
    if m:
        total = int(m.group(1))
    nums = [int(float(x)) for x in re.findall(r"(\d+(?:\.\d)?)\s*秒", value or "") if float(x) >= 1]
    if not nums:
        return "6秒"
    if max(nums) > 15:
        # 单个镜头超过 15 秒拍不出节奏。按「每镜最多约 12 秒」重新分镜，
        # 并保证合计正好等于标称时长——否则自检那关会报「镜头填不满」。
        total = int(total or 45)
        n = max(len(nums), -(-total // 12))       # 向上取整
        base, rest = divmod(total, n)
        out = [base + (1 if i >= n - rest else 0) for i in range(n)]
        return " / ".join("%d秒" % max(1, x) for x in out)
    return value


def parse_script_text(text):
    """解析行式标记格式 -> 和原来 JSON 同构的 dict。解析不动就抛错。"""
    t = text.replace("\r", "")
    t = re.sub(r"^```[a-zA-Z]*\s*", "", t.strip())
    t = re.sub(r"\s*```$", "", t)
    fields = {}
    cur = None
    for raw in t.split("\n"):
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"^([^:：]{1,6})\s*[:：]\s*(.*)$", line)
        if m and m.group(1).strip() in FIELD_MAP:
            cur = FIELD_MAP[m.group(1).strip()]
            fields[cur] = m.group(2).strip()
        elif cur:
            fields[cur] = (fields.get(cur, "") + line).strip()

    hooks = [fields.get(k, "").strip() for k in ("钩子1", "钩子2", "钩子3")]
    hooks = [h for h in hooks if h]
    paras = [fields.get(k, "").strip() for k in ("段1", "段2", "段3")]
    paras = [p for p in paras if p]
    if len(hooks) < 2 or len(paras) < 2:
        raise ValueError("行式输出里没解析全（钩子 %d 条、正文 %d 段）" % (len(hooks), len(paras)))

    cover = [fields.get("封面1", "").strip(), fields.get("封面2", "").strip()]
    if not any(cover) and fields.get("封面"):
        cover = [x.strip() for x in fields["封面"].split("/") if x.strip()]
    sp = {
        "方式": fields.get("方式", ""),
        "拍什么": fields.get("拍什么", ""),
        "镜头时长": fix_shot_time(fields.get("镜头时长", ""), fields.get("时长", "")),
        "字幕": fields.get("字幕", ""),
    }
    return {
        "序号": int(re.sub(r"\D", "", fields.get("序号", "0")) or 0),
        "角度": fields.get("角度", ""),
        "钩子": hooks,
        "正文": paras,
        "互动句": fields.get("互动", ""),
        "封面对句": [c for c in cover if c],
        "拍摄方案": sp,
        "预估时长": fields.get("时长", ""),
    }


def parse_rank_text(text):
    """解析发布顺序：只留含「序号」的行，去掉行首的 1. 2. 编号。"""
    items = []
    for raw in text.replace("\r", "").split("\n"):
        line = raw.strip()
        if "序号" not in line:
            continue
        line = re.sub(r"^\s*[-*•]?\s*\d+\s*[.、)]\s*", "", line)
        if line:
            items.append(line)
    if len(items) < 2:
        raise ValueError("发布顺序没解析出来（只拿到 %d 行）" % len(items))
    return items


# ---------------------------------------------------------------- 万方数报警
# 同一张卡里出现两个不同「万立方 / 万平方米」量级的数字，多半是模型把素材里
# 两个不同的量混进了同一条（比如第 1 条卡里 8 万和 18 万都塞进了底板）。
# 模型分不清哪个是真的，这里只报警、不替它改——改哪个得人来判断。
WAN_PAT = re.compile(
    r"(\d+(?:\.\d+)?)\s*万\s*(?:立\s*方|立方|方|立方米|平方米|平方|平米|m3|m2)",
    re.IGNORECASE)


def check_wanfang(card):
    """card 是 parse_script_text 出来的那条 dict。返回报警文案，没有就返回空串。"""
    parts = [card.get("角度", "")]
    parts += list(card.get("钩子", []))
    parts += list(card.get("正文", []))
    parts += list(card.get("封面对句", []))
    parts.append(card.get("互动句", ""))
    sp = card.get("拍摄方案", {}) or {}
    parts.append(sp.get("字幕", ""))
    text = "\n".join(p for p in parts if p)
    vals = []
    for m in WAN_PAT.finditer(text):
        num = float(m.group(1))
        if num not in vals:
            vals.append(num)
    if len(vals) >= 2:
        nums = "、".join("%g万" % v for v in vals)
        return ("⚠️ 这条卡里出现 %d 个不同的万方数（%s）。"
                "多半是模型把素材里两个不同的量混进了同一条，发之前必须回素材核对，统一成一个数。"
                % (len(vals), nums))
    return ""


# ------------------------------------------------------- 口径与镜头时长校验
# 两类同卡自相矛盾，肉眼看容易漏：
# ① 钩子给单值、正文给区间（"重两成" vs "重两成到五成"），观众听到两个口径；
# ② 拍摄方案镜头秒数加起来填不满标称时长，照着拍中间是空的。
CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
CHENG_PAT = re.compile(r"([一二两三四五六七八九十]|\d+)\s*成")
RANGE_SEP = r"(?:到|至|~|～|—|–|-|－)"
PCT_RANGE_PAT = re.compile(
    r"(\d+(?:\.\d+)?)\s*[%％]\s*" + RANGE_SEP + r"\s*(\d+(?:\.\d+)?)\s*[%％]")
PCT_PAT = re.compile(r"(\d+(?:\.\d+)?)\s*[%％]")


def cheng_to_pct(text):
    """把「两成」这类说法统一成百分比，才能和 % 写法比。"""
    def rep(m):
        s = m.group(1)
        if s.isdigit():
            return "%d%%" % (int(s) * 10)
        return "%d%%" % (CN_NUM[s] * 10) if s in CN_NUM else m.group(0)
    return CHENG_PAT.sub(rep, text)


def check_pct(card):
    """只抓一种：钩子只给一个单值、正文给区间，且单值正好等于区间某一端。
    其余情况一律不猜——宁可漏报，也不能乱报，报警一多就没人看了。"""
    hook_t = cheng_to_pct("\n".join(card.get("钩子") or []))
    body_t = cheng_to_pct("\n".join(card.get("正文") or []))
    hook_vals = sorted(set(float(v) for v in
                           PCT_PAT.findall(PCT_RANGE_PAT.sub(" ", hook_t))))
    body_ranges = [(float(a), float(b)) for a, b in PCT_RANGE_PAT.findall(body_t)]
    body_singles = PCT_PAT.findall(PCT_RANGE_PAT.sub(" ", body_t))
    if len(hook_vals) == 1 and body_ranges and not body_singles:
        v = hook_vals[0]
        for a, b in body_ranges:
            if v == a or v == b:
                return ("⚠️ 钩子写的是单值 %g%%，正文给的是 %g%%–%g%% 区间，同一个量两个口径。"
                        "发布前定死一个：钩子改成区间，或正文改成同一个单值。" % (v, a, b))
    return ""


def check_duration(card):
    """镜头秒数合计 vs 标称时长，差过 20% 就报；时长都没写也报。"""
    sp = card.get("拍摄方案", {}) or {}
    total_text = card.get("预估时长", "") or ""
    m = re.search(r"(\d+(?:\.\d+)?)\s*秒", total_text)
    if not m:
        m2 = re.search(r"(\d+(?:\.\d+)?)\s*分", total_text)
        if m2:
            total = float(m2.group(1)) * 60
        else:
            return ("⚠️ 这条卡没写预估时长（多半是重试后补出来的一条，字段不全）。"
                    "发布前自己定一个时长，再按它配够镜头。")
    else:
        total = float(m.group(1))
    shots = [float(x) for x in
             re.findall(r"(\d+(?:\.\d+)?)\s*秒", sp.get("镜头时长", "") or "")]
    if not shots:
        return ""
    got = sum(shots)
    if total <= 0 or got <= 0:
        return ""
    gap = total - got
    if gap / total > 0.2:
        return ("⚠️ 镜头秒数合计 %g 秒，标称时长 %g 秒，差 %g 秒（%d%%）——照这个方案拍，"
                "画面填不满时间轴。要么把时长改成 %g 秒，要么补 %g 秒的镜头。"
                % (got, total, gap, round(gap / total * 100), got, gap))
    return ""


def check_card(card):
    """一张卡跑全部校验，返回文案列表（空列表=没问题）。"""
    return [msg for msg in (check_wanfang(card), check_pct(card), check_duration(card)) if msg]


def call_text(messages, temperature, max_tokens, parser, what="调用"):
    """调一次模型并用 parser 解析。失败自动重试，最多三次（Day 8 的规矩）。"""
    retried = False
    msgs = messages
    for attempt in range(3):
        try:
            raw, usage = call_model(msgs, temperature=temperature if attempt == 0 else 0.3,
                                    max_tokens=max_tokens)
        except RuntimeError as e:
            if "429" in str(e) and attempt < 2:
                print("[%s] 限流，等 25 秒重试" % what)
                time.sleep(25)
                retried = True
                continue
            raise
        if not raw or not raw.strip():
            if attempt == 2:
                raise ValueError("%s：模型三次都返回了空内容（思考过程把 token 额度吃光了，或服务抽风）。等一分钟重试。" % what)
            retried = True
            print("[%s] 返回是空的，重发" % what)
            continue
        try:
            return parser(raw), usage, retried
        except Exception as e:
            if attempt == 2:
                raise ValueError("%s：连着三次没按格式来（%s）。重试一次，还不行把黑窗口整段贴给我。" % (what, e))
            retried = True
            print("[%s] 第 %d 次没按格式来，重发" % (what, attempt + 1))
            msgs = messages + [
                {"role": "assistant", "content": raw[:2500]},
                {"role": "user", "content": "你刚才没有严格按行格式来。重发一次：每行以规定字段名加冒号开头，不要 JSON，不要代码块，不要解释。"},
            ]


# ---------------------------------------------------------------- 主流程：三段流水线
def validate_input(body):
    """输入闸门。注意：前端 maxlength 只是方便，能改前端的人照样绕得过，
    所以真正的门必须在这里。提交时拦一次，跑之前再拦一次，双保险。"""
    if not ((body.get("material") or "").strip() or (body.get("scene") or "").strip()
            or (body.get("numbers") or "").strip()):
        raise ValueError("三个输入全是空的。至少给一段资料，或一句你亲眼见过的现场细节。")
    for k, limit in MAX_INPUT.items():
        v = body.get(k, "") or ""
        if len(v) > limit:
            raise ValueError("「%s」太长了（%d 字，上限 %d 字）。截短再试：多出来的部分既费钱也不提升质量。"
                             % (INPUT_LABEL[k], len(v), limit))


def generate(body, user):
    material = body.get("material", "")
    scene = body.get("scene", "")
    numbers = body.get("numbers", "")
    jargon = body.get("jargon", "")
    vtype = body.get("type", "技术讲解")

    validate_input(body)

    base_user = build_user_prompt(material, scene, numbers, jargon, vtype)
    t0 = time.time()
    total_usage = {}
    retried_any = False

    def add_usage(u):
        for k, v in u.items():
            if isinstance(v, int):
                total_usage[k] = total_usage.get(k, 0) + v

    # ---- 第 1 段：判断素材 + 规划 5 个角度（一次小调用）----
    print("[1/3] 分析素材、规划角度")
    plan, u, r = call_text(
        [{"role": "system", "content": SYSTEM_PROMPT + "\n\n" + ANALYZE_FORMAT},
         {"role": "user", "content": base_user}],
        temperature=0.5, max_tokens=3000, parser=parse_plan_text, what="角度规划")
    add_usage(u)
    retried_any = retried_any or r
    angles = plan.get("角度规划", [])
    if not isinstance(angles, list) or len(angles) < 2:
        raise ValueError("角度规划没规划出来（只拿到 %s 条）。重试一次。" % len(angles))
    for i, a in enumerate(angles, 1):
        a["序号"] = i
    assign_lines(angles, plan.get("适配检查", {}).get("分线", ""))

    # ---- 第 2 段：每个角度单独一次调用，5 条并行 ----
    print("[2/3] 并行写 %d 条脚本" % len(angles))

    def write_one(a):
        """单条脚本写两次：第一次 0.85 温度，失败降到 0.55 再来一遍。
        一条写坏不能连累另外四条，也不能让用户整次重跑。"""
        last = None
        for attempt in range(2):
            try:
                data, u2, r2 = call_text(
                    [{"role": "system", "content": SYSTEM_PROMPT + "\n\n" + WRITE_FORMAT},
                     {"role": "user", "content": write_one_prompt(base_user, a, angles, plan.get("适配检查", {}).get("分线", ""), plan.get("适配检查", {}).get("建议结构", ""))}],
                    temperature=0.85 if attempt == 0 else 0.55,
                    max_tokens=4000, parser=parse_script_text,
                    what="第%s条" % a.get("序号"))
                data["序号"] = a["序号"]
                data["角度"] = a.get("角度", data.get("角度", ""))
                data["线"] = a.get("线", "")
                return data, u2, (r2 or attempt > 0)
            except Exception as e:
                last = e
                print("[失败] 第 %s 条 第 %d 次：%s" % (a.get("序号"), attempt + 1, e), flush=True)
                if attempt == 0:
                    print("[重试] 第 %s 条换低温度补一次" % a.get("序号"), flush=True)
        raise RuntimeError(str(last))

    scripts, failed = [], []
    with ThreadPoolExecutor(max_workers=min(5, len(angles))) as pool:
        futs = {pool.submit(write_one, a): a for a in angles}
        for fut, a in futs.items():
            try:
                s, u2, r2 = fut.result()
                scripts.append(s)
                add_usage(u2)
                retried_any = retried_any or r2
            except Exception as e:
                print("[失败] 第 %s 条最终放弃：%s" % (a.get("序号"), e), flush=True)
                failed.append((a, str(e)[:160]))

    if not scripts:
        raise ValueError("五条全部没写出来。换个素材重试一次，还失败就把黑窗口整段贴给我。")
    scripts.sort(key=lambda s: s.get("序号", 0))

    # ---- 卡内自检：万方数 / 百分比口径 / 镜头秒数 ----
    wanfang, alerts = {}, {}
    for s in scripts:
        msgs = check_card(s)
        if msgs:
            alerts[str(s.get("序号"))] = "\n".join(msgs)
        w = check_wanfang(s)
        if w:
            wanfang[str(s.get("序号"))] = w

    # ---- 若模型没给分线、未打标，按内容推断一条展示用主线（只用于展示/回看）----
    for s in scripts:
        if not s.get("线"):
            s["线"] = infer_line(script_text(s))

    # ---- 第 3 段：按前 3 秒留人能力排序（一次小调用）----
    print("[3/3] 排发布顺序")
    brief = "\n".join("第%s条 角度：%s 首个钩子：%s" % (
        s.get("序号"), s.get("角度"), (s.get("钩子") or [""])[0]) for s in scripts)
    rank, u3, r3 = call_text(
        [{"role": "system", "content": SYSTEM_PROMPT + "\n\n" + RANK_FORMAT},
         {"role": "user", "content": "素材背景：\n" + base_user + "\n\n五条脚本：\n" + brief}],
        temperature=0.2, max_tokens=2500, parser=parse_rank_text, what="发布排序")
    add_usage(u3)
    retried_any = retried_any or r3

    elapsed = time.time() - t0
    data = {
        "适配检查": plan.get("适配检查", {}),
        "角度规划": angles,
        "脚本": scripts,
        "发布顺序": rank if isinstance(rank, list) else rank.get("发布顺序", []),
        "万方数报警": wanfang,
        "校验报警": alerts,
    }

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    my_dir = user_dir(user["id"])          # 写进谁的家，由登录态决定，前端说了不算
    md_path = os.path.join(my_dir, stamp + ".md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("# 脚本生成记录 %s\n\n" % stamp)
        f.write("生成者：%s（%s）\n" % (user["nickname"], user["email"]))
        f.write("模型：%s  调用次数：%d  有重试：%s  耗时：%.1f 秒\n" % (
            MODEL, 2 + len(scripts) + (1 if rank else 0), "是" if retried_any else "否", elapsed))
        f.write("token：prompt %s / completion %s / total %s\n" % (
            total_usage.get("prompt_tokens", "?"),
            total_usage.get("completion_tokens", "?"),
            total_usage.get("total_tokens", "?")))
        _c = cost_of(total_usage)
        f.write("成本：约 ¥%.4f（$%.4f，%s价；缓存命中 %d / 未命中 %d / 输出 %d）\n" % (
            _c["cny"], _c["usd"], "高峰" if _c["peak"] else "闲时", _c["hit"], _c["miss"], _c["out"]))
        if failed:
            f.write("没写出来的条：%s\n" % "、".join(
                "第%s条(%s)" % (a.get("序号"), a.get("角度")) for a, _ in failed))
            for a, why in failed:
                f.write("  第%s条 失败原因：%s\n" % (a.get("序号"), why))
        if alerts:
            f.write("校验报警：%d 条卡没通过自检，见下方「校验报警」段\n" % len(alerts))
        f.write("\n## 输入\n\n资料片段：\n%s\n\n现场画面：%s\n数字：%s\n行话：%s\n类型：%s\n\n" % (
            material.strip() or "（空）", scene.strip(), numbers.strip(), jargon.strip(), vtype))
        f.write("## 角度规划\n\n")
        for a in angles:
            f.write("- %s. %s —— %s\n" % (a.get("序号"), a.get("角度"), a.get("一句话", "")))
        f.write("\n## 输出（原始 JSON）\n\n```json\n%s\n```\n" % json.dumps(data, ensure_ascii=False, indent=2))

        f.write("\n## 可读版\n\n")
        v = data.get("适配检查", {})
        f.write("适配检查：%s —— %s\n" % (v.get("结论", ""), v.get("理由", "")))
        if v.get("建议结构"):
            f.write("建议结构：%s\n" % v.get("建议结构"))
        if v.get("分线"):
            f.write("分线约束：%s\n" % v.get("分线"))
        f.write("\n")
        for s in scripts:
            line_tag = ("（主线：%s）" % s.get("线")) if s.get("线") else ""
            f.write("### %s. %s%s\n" % (s.get("序号", "?"), s.get("角度", ""), line_tag))
            for i, h in enumerate(s.get("钩子", []), 1):
                f.write("钩子%s：%s\n" % ("①②③"[i - 1] if i <= 3 else i, h))
            for i, p in enumerate(s.get("正文", []), 1):
                f.write("第%d段：%s\n" % (i, p))
            f.write("互动：%s\n" % s.get("互动句", ""))
            cp = s.get("封面对句", [])
            if cp:
                f.write("封面：%s / %s\n" % (cp[0], cp[1] if len(cp) > 1 else ""))
            sp = s.get("拍摄方案", {})
            f.write("拍摄：%s｜拍 %s｜%s｜字幕：%s\n" % (
                sp.get("方式", ""), sp.get("拍什么", ""), sp.get("镜头时长", ""), sp.get("字幕", "")))
            f.write("时长：%s\n\n" % s.get("预估时长", ""))
        f.write("\n### 校验报警\n")
        if alerts:
            for k, msg in alerts.items():
                f.write("- 第%s条：%s\n" % (k, msg.replace("\n", " ")))
        else:
            f.write("- 无（万方数一致、口径一致、镜头秒数对得上时长）\n")
        f.write("### 发布顺序\n")
        for line in data.get("发布顺序", []):
            f.write("- %s\n" % line)

    print("[输出] 已存 %s" % md_path)
    print("[账单] %d 次调用｜prompt %s / completion %s / total %s｜耗时 %.1f 秒%s" % (
        2 + len(scripts) + (1 if rank else 0),
        total_usage.get("prompt_tokens", "?"),
        total_usage.get("completion_tokens", "?"),
        total_usage.get("total_tokens", "?"),
        elapsed, "（含重试）" if retried_any else ""))

    if alerts:
        print("[报警] 有 %d 条卡没通过自检（万方数/口径/镜头秒数），已标注，发之前逐条核对" % len(alerts))

    return {
        "ok": True,
        "data": data,
        "meta": {
            "model": MODEL,
            "elapsed": round(elapsed, 1),
            "retried": retried_any,
            "calls": 2 + len(scripts) + (1 if rank else 0),
            "failed": len(failed),
            "warnings": len(alerts),
            "usage": total_usage,
            "cost": cost_of(total_usage),
            "saved": os.path.relpath(md_path, HERE),
        },
    }


# ---------------------------------------------------------------- HTTP
# ---------------------------------------------------------------- 读 PDF / 文本文件
MAX_MATERIAL_CHARS = 4000          # 资料片段上限，超了截断，省 token


def extract_pdf_text(raw):
    """返回 (页数, 正文, 几乎没字的页数)。扫描件没文字层，会返回很少的字。"""
    import io
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ValueError("没装 pypdf，读不了 PDF。在黑窗口里执行：pip install pypdf   装完重开服务。")
    reader = PdfReader(io.BytesIO(raw))
    pages = len(reader.pages)
    chunks, blank = [], 0
    for pg in reader.pages:
        try:
            t = pg.extract_text() or ""
        except Exception:
            t = ""
        if len(t.strip()) < 10:
            blank += 1
        chunks.append(t.strip())
    return pages, "\n".join(c for c in chunks if c), blank


# 这些行是 PDF 里的封面、版权声明、期刊声明，对写脚本没用，纯粹的 token 垃圾
BOILER_PAT = re.compile(
    r"网络首发|中国学术期刊|版权|出版管理条例|期刊出版管理规定|学术不端|编辑部|"
    r"引用格式|DOI[：:]|ISSN|CN\s*\d|录用定稿|排版定稿|整期定稿|纸质期刊|光盘版|"
    r"不得修改论文题目|E-?mail|收稿日期|基金项目|作者简介|万方数据|维普|知网|"
    r"^\s*第\s*\d+\s*页|https?://\S+$")

# 正文起点标志：找到就从这里开始取，前面的封面和声明全扔掉
BODY_START = re.compile(r"(摘\s*要|Abstract|关\s*键\s*词|引\s*言|绪\s*论|^1\s*[、.．]?\s*(前\s*言|总\s*则|范\s*围)|"
                        r"工程概况|概\s*述|^一[、.]\s*\S)")


def tidy_text(text):
    """把 PDF 提取出来的脏文本洗一遍：去页眉页脚、去版权声明、合并断行。
    返回 (干净正文, 说明dict)。"""
    raw_lines = [l.strip() for l in text.splitlines()]
    lines = [l for l in raw_lines if l]

    # 1) 页眉页脚：同一行在多页重复出现（>=3 次），基本就是页眉页脚
    from collections import Counter
    cnt = Counter(lines)
    repeated = {l for l, n in cnt.items() if n >= 3 and len(l) < 60}
    kept = [l for l in lines if l not in repeated]

    # 2) 版权/期刊声明行
    kept2 = [l for l in kept if not BOILER_PAT.search(l)]

    # 3) 合并被 PDF 硬折断的句子：上一行不以句末标点结尾、且长度接近整行，就接上
    merged, buf = [], ""
    for l in kept2:
        if buf and not re.search(r"[。！？；：」』）\]】]$", buf) and len(buf) > 12:
            buf += l if re.search(r"[\u4e00-\u9fa5]", l[:1]) is None else l
        else:
            if buf:
                merged.append(buf)
            buf = l
    if buf:
        merged.append(buf)

    # 4) 从正文起点开始取（论文封面页、声明页都在前面）
    body = "\n".join(merged)
    cut = 0
    m = BODY_START.search(body)
    if m and 0 < m.start() < len(body) * 0.6:
        cut = m.start()
        body = body[cut:]

    info = {
        "去重行": len(repeated),
        "去声明行": len(kept) - len(kept2),
        "跳过开头": cut,
    }
    return body, info


def extract_any(filename, raw):
    name = (filename or "").lower()
    if name.endswith(".pdf") or raw[:4] == b"%PDF":
        pages, text, blank = extract_pdf_text(raw)
        if len(text) < 50:
            raise ValueError(
                "这份 PDF 读不出字（%d 页里 %d 页几乎是空的）。它大概率是扫描件或图片版，"
                "没有文字层。办法：用 WPS/Adobe 的「导出 PDF 为可编辑文本」，或者直接截图把关键段落粘进来。"
                % (pages, blank))
        clean, info = tidy_text(text)
        info.update({"页数": pages, "空页": blank, "原字数": len(text)})
        return clean, info
    for enc in ("utf-8", "gbk", "utf-16"):
        try:
            clean, info = tidy_text(raw.decode(enc))
            return clean, info
        except UnicodeDecodeError:
            continue
    raise ValueError("这个文件既不是 PDF，也不是能识别的文本（试过 utf-8 / gbk）。")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload, ctype="application/json; charset=utf-8", cookies=None):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for c in (cookies or []):
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self.wfile.write(raw)
        # 每个请求留一行日志。上线当天排查问题，全靠这一行行往下看。
        try:
            ui = (self._me() or {}).get("id")
            log("HTTP", "%s %s -> %d%s" % (self.command, self.path.split("?")[0], code,
                                          (" u%s" % ui) if ui else ""))
            if code >= 500:
                msg = ""
                if isinstance(payload, dict):
                    msg = str(payload.get("error", ""))
                LAST_ERROR["msg"] = "%s %s %d %s" % (self.command, self.path.split("?")[0], code, msg[:120])
                LAST_ERROR["ts"] = time.time()
        except Exception:
            pass

    # ---- 认证小工具 ----
    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == name:
                    return v
        return ""

    def _me(self):
        return session_user(self._cookie("sid"))

    def _require(self):
        me = self._me()
        if not me:
            self._send(401, {"ok": False, "error": "没登录或登录过期了，重新登录一次。"})
        return me

    @staticmethod
    def _sid_cookie(token, keep=True):
        max_age = SESSION_DAYS * 86400 if keep else 0
        # HttpOnly：JS 读不到这个 Cookie，XSS 也偷不走登录态
        # SameSite=Lax：别的网站发起的请求带不上它，挡掉大部分 CSRF
        return "sid=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d" % (token, max_age)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            fp = os.path.join(HERE, "index.html")
            if not os.path.exists(fp):
                self._send(500, b"index.html not found", "text/plain; charset=utf-8")
                return
            with open(fp, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
            return
        if path == "/api/me":
            me = self._me()
            self._send(200, {"ok": True, "user": me})
            return
        if path == "/config":
            me = self._me()
            self._send(200, {"model": MODEL, "key_ready": bool(KEY), "user": me, "version": VERSION})
            return
        if path == "/api/health":
            # 上线以后第一个要敲的地址。它不给你秘密，只告诉你「活着没有、钥匙在不在」。
            ok_db = True
            try:
                with db() as conn:
                    conn.execute("SELECT 1").fetchone()
            except Exception:
                ok_db = False
            self._send(200, {
                "ok": True,
                "version": VERSION,
                "code_rev": 3,
                "jobs_in_table": _jobs_count(),
                "key_ready": bool(KEY),
                "key_from": KEY_SRC or "没有",
                "db": ok_db,
                "model": MODEL,
                "daily_cap": DAILY_CAP,
                "uptime_s": int(time.time() - BOOT),
                "last_error": LAST_ERROR["msg"] or "无",
            })
            return
        if path == "/api/job":
            me = self._require()
            if not me:
                return
            _purge_jobs()
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[-1] if "?" in self.path else "")
            job_id = (qs.get("id") or [""])[0]
            snap = {"state": "gone"}
            with db() as conn:
                row = conn.execute("SELECT * FROM jobs WHERE id=? AND user_id=?",
                                   (job_id, me["id"])).fetchone()
            if row is not None:
                age = time.time() - row["created"]
                if row["state"] == "running" and age > JOB_STUCK_SECS:
                    snap = {"state": "error", "elapsed": round(age, 1),
                            "error": "任务卡住了（服务中途重启过）。重新提交一次。"}
                else:
                    snap = {"state": row["state"], "elapsed": round(age, 1)}
                    if row["state"] == "done":
                        snap["result"] = json.loads(row["result"] or "{}")
                    elif row["state"] == "error":
                        try:
                            snap["error"] = json.loads(row["result"] or "{}").get("error", "生成失败")
                        except Exception:
                            snap["error"] = "生成失败"
            self._send(200, dict({"ok": True}, **snap))
            return
        if path == "/api/history":
            me = self._require()
            if not me:
                return
            items = []
            try:
                names = os.listdir(user_dir(me["id"]))
            except OSError:
                names = []
            for n in names:
                if not n.endswith(".md"):
                    continue
                fp = os.path.join(user_dir(me["id"]), n)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                items.append({
                    "name": n,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                })
            items.sort(key=lambda x: -x["mtime"])
            self._send(200, {"ok": True, "items": items, "owner": me["nickname"]})
            return
        if path == "/api/record":
            me = self._require()
            if not me:
                return
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[-1] if "?" in self.path else "")
            name = (qs.get("name") or [""])[0]
            # 只允许纯文件名，堵住路径穿越
            if (not name.endswith(".md")) or os.path.basename(name) != name or "/" in name or "\\" in name:
                self._send(400, {"ok": False, "error": "文件名不对。"})
                return
            # 只在「自己的文件夹」里找。别人的文件名就算知道也读不到。
            fp = os.path.join(user_dir(me["id"]), name)
            if not os.path.isfile(fp):
                self._send(404, {"ok": False, "error": "找不到这份记录：" + name})
                return
            with open(fp, "rb") as f:
                self._send(200, {"ok": True, "name": name, "content": f.read().decode("utf-8", "ignore")})
            return
        self._send(404, {"error": "没有这个地址"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/api/generate", "/api/start", "/api/extract", "/api/register", "/api/login", "/api/logout"):
            self._send(404, {"ok": False, "error": "没有这个接口"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 25 * 1024 * 1024:
                self._send(413, {"ok": False, "error": "文件超过 25MB，换个小点的。"})
                return
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:
            self._send(400, {"ok": False, "error": "前端发过来的不是合法 JSON"})
            return

        # ---- 注册 ----
        if path == "/api/register":
            email = norm_email(body.get("email"))
            nick = (body.get("nickname") or "").strip()
            pwd = body.get("password") or ""
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                self._send(400, {"ok": False, "error": "邮箱格式不对。"})
                return
            if len(pwd) < 8:
                self._send(400, {"ok": False, "error": "密码至少 8 位。短密码是最容易被撞开的门。"})
                return
            if not nick:
                nick = email.split("@")[0]
            try:
                with db() as conn:
                    cur = conn.execute("INSERT INTO users(email, nickname, pwd, created) VALUES(?,?,?,?)",
                                       (email, nick, hash_password(pwd), time.time()))
                    uid = cur.lastrowid
                    # 第一个「真人」注册时，把 v1 的老记录归给他；测试探针账号不算第一个
                    first = conn.execute(
                        "SELECT COUNT(*) c FROM users WHERE email NOT LIKE '%@probe.local'"
                    ).fetchone()["c"] == 1
            except sqlite3.IntegrityError:
                self._send(409, {"ok": False, "error": "这个邮箱注册过了，直接登录。"})
                return
            moved = claim_legacy(uid) if (first and not email.endswith("@probe.local")) else 0
            if moved:
                print("[迁移] 老记录 %d 份归到 u%d（第一个注册的人）" % (moved, uid))
            token = create_session(uid)
            print("[注册] %s（u%d）" % (email, uid))
            self._send(200, {"ok": True, "user": {"id": uid, "email": email, "nickname": nick},
                             "claimed": moved}, cookies=[self._sid_cookie(token)])
            return

        # ---- 登录 ----
        if path == "/api/login":
            email = norm_email(body.get("email"))
            pwd = body.get("password") or ""
            if too_many_fails(email):
                self._send(429, {"ok": False, "error": "这个邮箱试错次数太多，等 10 分钟再试。"})
                return
            with db() as conn:
                row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            # 邮箱不存在和密码错，回同一句话：不给撞库的人探路的信息
            if (not row) or (not verify_password(pwd, row["pwd"])):
                note_fail(email)
                self._send(401, {"ok": False, "error": "邮箱或密码不对。"})
                return
            FAILED.pop(email, None)
            token = create_session(row["id"])
            print("[登录] %s（u%d）" % (email, row["id"]))
            self._send(200, {"ok": True, "user": {"id": row["id"], "email": row["email"],
                                                  "nickname": row["nickname"]}},
                       cookies=[self._sid_cookie(token)])
            return

        # ---- 退出 ----
        if path == "/api/logout":
            token = self._cookie("sid")
            if token:
                with db() as conn:
                    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            self._send(200, {"ok": True}, cookies=[self._sid_cookie("", keep=False)])
            return

        # ---- 以下都需要登录 ----
        me = self._require()
        if not me:
            return

        # ---- 只做提取，不调模型，不花钱 ----
        if path == "/api/extract":
            try:
                raw = base64.b64decode((body.get("b64") or "").split(",")[-1])
            except Exception:
                self._send(400, {"ok": False, "error": "文件内容解码失败，重新选一次文件。"})
                return
            try:
                text, info = extract_any(body.get("filename", ""), raw)
                cut = len(text) > MAX_MATERIAL_CHARS
                self._send(200, {
                    "ok": True,
                    "text": text[:MAX_MATERIAL_CHARS],
                    "chars": len(text),
                    "truncated": cut,
                    "info": info,
                    "filename": body.get("filename", ""),
                })
            except ValueError as e:
                self._send(400, {"ok": False, "error": str(e)})
            except Exception as e:
                print("[提取失败] %r" % e)
                self._send(500, {"ok": False, "error": "读文件时程序出错：%r" % e})
            return

        # ---- 异步生成：提交只要不到 1 秒，结果用 /api/job 轮询拿 ----
        if path == "/api/start":
            if not KEY:
                log("错误", "任务被拦：服务端没有密钥")
                self._send(500, {"ok": False, "error": "服务端没有密钥。"})
                return
            used = gen_count_today(me["id"])
            if used >= DAILY_CAP:
                log("限额", "user=%s 今日已用 %d 次，拒绝" % (me["id"], used))
                self._send(429, {"ok": False, "error": "今天这个账号的生成次数用完了（每天 %d 次，防额度被刷）。明天再来。" % DAILY_CAP})
                return
            try:
                validate_input(body)
            except ValueError as e:
                self._send(400, {"ok": False, "error": str(e)})
                return
            _purge_jobs()
            job_id = secrets.token_urlsafe(12)
            with db() as conn:
                conn.execute("INSERT INTO jobs(id, user_id, state, result, body, created) VALUES(?,?,?,?,?,?)",
                             (job_id, me["id"], "running", None,
                              json.dumps(body, ensure_ascii=False), time.time()))
            threading.Thread(target=_run_job, args=(job_id,), daemon=True).start()
            log("任务", "job=%s user=%s 提交（今日第 %d 次）" % (job_id, me["id"], used + 1))
            self._send(200, {"ok": True, "job": job_id})
            return

        if not KEY:
            log("错误", "生成被拦：服务端没有密钥")
            self._send(500, {"ok": False, "error": "服务端没有密钥。设好环境变量 DEEPSEEK_API_KEY 后，必须重开 cmd 再运行 python server.py。"})
            return

        # 花钱的接口必须有上限。链接一旦被转发出去，没有闸就是敞开的钱包。
        used = gen_count_today(me["id"])
        if used >= DAILY_CAP:
            log("限额", "user=%s 今日已用 %d 次，拒绝" % (me["id"], used))
            self._send(429, {"ok": False, "error": "今天这个账号的生成次数用完了（每天 %d 次，防额度被刷）。明天再来。" % DAILY_CAP})
            return
        t0 = time.time()
        try:
            res = generate(body, me)
            gen_mark(me["id"], True)
            log("生成", "user=%s 成功 用时 %.1fs（今日第 %d 次）" % (me["id"], time.time() - t0, used + 1))
            self._send(200, res)
        except ValueError as e:
            gen_mark(me["id"], False)
            log("生成", "user=%s 参数错误：%s" % (me["id"], str(e)[:120]))
            self._send(400, {"ok": False, "error": str(e)})
        except RuntimeError as e:
            gen_mark(me["id"], False)
            log("生成", "user=%s 模型侧失败：%s" % (me["id"], str(e)[:120]))
            self._send(502, {"ok": False, "error": str(e)})
        except Exception as e:
            gen_mark(me["id"], False)
            log("异常", "user=%s %r" % (me["id"], e))
            self._send(500, {"ok": False, "error": "程序内部出错：%r。把黑窗口里的红字整段贴给我。" % e})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    init_db()
    _fail_stale_jobs()
    os.makedirs(OUT_DIR, exist_ok=True)
    if not KEY:
        print("=" * 60)
        print("警告：没读到密钥。网页能开，但点生成会报错。")
        print("本地：在 cmd 里 setx DEEPSEEK_API_KEY 你的密钥，然后重开 cmd")
        print("云上：在项目目录放一个 key.txt，内容就是密钥本身")
        print("=" * 60)
    log("启动", "%s 监听 %s:%d 密钥来源=%s 模型=%s 每日上限=%d" %
        (VERSION, HOST, PORT, KEY_SRC or "无", MODEL, DAILY_CAP))
    print("地址：http://%s:%d" % (HOST, PORT))
    print("日志：%s（每个请求一行）" % LOG_PATH)
    print("体检：http://%s:%d/api/health" % (HOST, PORT))
    print("-" * 60)
    # 云端不许自己弹浏览器（没有桌面），本地才弹
    if not os.environ.get("DAY14_NOOPEN") and HOST == "127.0.0.1":
        try:
            webbrowser.open("http://%s:%d" % (HOST, PORT))
        except Exception:
            pass
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
