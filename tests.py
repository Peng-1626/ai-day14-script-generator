# -*- coding: utf-8 -*-
"""
Day 15 的三条测试用例。明天上线前必须全过。

跑法：python tests.py
不调模型、不花钱。想连真模型一起测：python tests.py --full（会花约 2 万 token）

三组对应 v1 的三个核心，T7 是 v2 新增的登录与隔离：
  T1 输入   —— PDF/txt 能读进来，读不出的给明确报错
  T2 存与看 —— 结果落盘、历史接口能列出、能按名字读回、路径穿越被拒
  T3 守门   —— 空输入给人话报错，不调模型不扣钱
  T7 登录   —— 认证、授权、数据隔离、密码不明文

登录之后所有接口都要带 Cookie，所以测试脚本自己先登录一个探针账号。
"""
import base64
import http.cookiejar
import json
import os
import sqlite3
import sys
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "http://127.0.0.1:8040"
DB = os.path.join(HERE, "app.db")
PASS, FAIL = [], []

PROBE_A = ("test-a@probe.local", "probe-a-123456", "探针甲")
PROBE_B = ("test-b@probe.local", "probe-b-123456", "探针乙")


def new_session():
    """一个独立浏览器：自己的 Cookie 罐。两个账号就是两个罐，互不串味。"""
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       urllib.request.HTTPCookieProcessor(jar))


OPENER = new_session()


def call(path, payload=None, opener=None):
    op = opener or OPENER
    if payload is None:
        req = urllib.request.Request(BASE + path)
    else:
        req = urllib.request.Request(BASE + path, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with op.open(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8") or "{}"
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"ok": False, "error": raw}


def ensure_account(triple, opener):
    """有就登录，没有就注册。测试账号一律用 @probe.local 后缀，不去领 v1 的老记录。"""
    email, pwd, nick = triple
    st, j = call("/api/login", {"email": email, "password": pwd}, opener)
    if st == 200 and j.get("ok"):
        return j["user"]
    st, j = call("/api/register", {"email": email, "password": pwd, "nickname": nick}, opener)
    if st == 200 and j.get("ok"):
        return j["user"]
    raise SystemExit("探针账号建不起来：%s" % j.get("error"))


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("  [%s] %s%s" % ("过" if ok else "挂", name, ("—— " + detail) if detail and not ok else ""))


def t1_input():
    print("T1 输入：文件能不能读进来（已登录）")
    # 1a 文字版 PDF 能读出正文
    pdf = r"C:/Users/Administrator/Desktop/2025工地文件/【贝嘉二期】施工图汇总2025.07.01/年产150万片塑料托盘制造项目-20250927(1).pdf"
    if os.path.exists(pdf):
        raw = open(pdf, "rb").read()
        st, j = call("/api/extract", {"filename": os.path.basename(pdf),
                                      "b64": base64.b64encode(raw).decode()})
        check("文字版 PDF 读出正文", j.get("ok") and j.get("chars", 0) > 500,
              "chars=%s" % j.get("chars"))
    else:
        check("文字版 PDF 读出正文", False, "测试文件不在，换一份再跑")
    # 1b 乱文件名给明确报错而不是崩
    st, j = call("/api/extract", {"filename": "x.pdf", "b64": "!!!不是base64!!!"})
    check("坏请求返回 400 人话报错", st == 400 and "解码失败" in j.get("error", ""))


def t2_store_and_view():
    print("T2 存与看：结果落了盘、能列出、能读回")
    # 自己造一份记录，不依赖账号里本来有什么
    st, me = call("/api/me")
    uid = me["user"]["id"]
    d = os.path.join(HERE, "输出记录", "u%d" % uid)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "测试用记录.md"), "w", encoding="utf-8") as f:
        f.write("# 测试用记录\n\n" + "这一行用来验证能读回。" * 30)
    st, j = call("/api/history")
    ok = st == 200 and j.get("ok") and isinstance(j.get("items"), list) and len(j["items"]) > 0
    check("历史接口列出记录", ok, "items=%s" % len(j.get("items", [])))
    if ok:
        name = j["items"][0]["name"]
        st2, j2 = call("/api/record?name=" + urllib.request.quote(name))
        check("按名字读回内容", st2 == 200 and j2.get("ok") and len(j2.get("content", "")) > 100)
        # 路径穿越必须被拒
        st3, j3 = call("/api/record?name=..%2Fserver.py")
        check("路径穿越被拒", st3 == 400 and not j3.get("ok"))
        st4, j4 = call("/api/record?name=" + urllib.request.quote("不存在.md"))
        check("找不到的文件给 404 人话", st4 == 404)


def t3_guard():
    print("T3 守门：空输入不调模型、不扣钱")
    st, j = call("/api/generate", {})
    ok = st == 400 and "至少" in j.get("error", "")
    check("空输入 400 且是人话", ok, "code=%s error=%s" % (st, j.get("error", "")[:60]))
    st, j = call("/api/record?name=abc.txt")
    check("非 md 文件名被拒", st == 400)


def t4_checker():
    print("T4 守门：同卡两个不同万方数必须报警")
    try:
        from server import check_wanfang
    except Exception as e:
        check("导入 check_wanfang", False, str(e)); return
    check("导入 check_wanfang", True)
    bad = {"角度": "底板浇筑", "钩子": ["8万立方，12台67米泵车"], "正文": ["18万立方抗渗混凝土，一次浇完"],
           "封面对句": ["8万立方不留缝"], "互动句": "", "拍摄方案": {"字幕": "8万立方抗渗混凝土"}}
    rb = check_wanfang(bad)
    check("两个不同万方数报警", bool(rb), (rb[:30] if rb else "未报警"))
    good = {"角度": "底板浇筑", "钩子": ["8万立方，12台67米泵车"], "正文": ["8万立方抗渗混凝土，一次浇完"],
            "封面对句": ["8万立方不留缝"], "互动句": "", "拍摄方案": {"字幕": "8万立方抗渗混凝土"}}
    check("单一万方数不报警", not check_wanfang(good))
    money = {"角度": "x", "钩子": ["造价18万"], "正文": ["预算20万"], "封面对句": [], "互动句": "", "拍摄方案": {"字幕": ""}}
    check("万元（无体积单位）不误报", not check_wanfang(money))


def t5_line_split():
    print("T5 适配检查：分线约束能被解析并映射到每条角度")
    try:
        from server import parse_plan_text, assign_lines
    except Exception as e:
        check("导入 parse_plan_text/assign_lines", False, str(e)); return
    check("导入 parse_plan_text/assign_lines", True)
    text = (
        "结论: 勉强\n"
        "理由: 素材透水地坪、现场填底板，分属两条线\n"
        "建议结构: 拆成两条发\n"
        "分线: 底板浇筑=1,2 | 透水地坪=3,4,5\n"
        "角度1: 泵车排布｜摆错一台压车\n"
        "角度2: 一次浇筑无冷缝｜不留拼接缝\n"
        "角度3: 透水系数｜每平方45升\n"
        "角度4: 摊铺窗口｜90分钟\n"
        "角度5: 保水养护｜14天\n"
    )
    try:
        plan = parse_plan_text(text)
    except Exception as e:
        check("解析带分线的 analyze 输出", False, str(e)); return
    v = plan["适配检查"]
    check("解析出分线字段", "底板浇筑=1,2" in v.get("分线", ""), v.get("分线", ""))
    angles = plan["角度规划"]
    for i, a in enumerate(angles, 1):
        a["序号"] = i
    assign_lines(angles, v.get("分线", ""))
    check("序号1,2 打标为底板浇筑", angles[0].get("线") == "底板浇筑" and angles[1].get("线") == "底板浇筑",
          "%s / %s" % (angles[0].get("线"), angles[1].get("线")))
    check("序号3-5 打标为透水地坪", all(a.get("线") == "透水地坪" for a in angles[2:5]))
    text2 = text.replace("分线: 底板浇筑=1,2 | 透水地坪=3,4,5", "分线: 统一=1,2,3,4,5")
    plan2 = parse_plan_text(text2)
    a2 = plan2["角度规划"]
    for i, a in enumerate(a2, 1):
        a["序号"] = i
    assign_lines(a2, plan2["适配检查"].get("分线", ""))
    check("统一分线：全部打标为统一", all(a.get("线") == "统一" for a in a2))


def t6_alerts():
    print("T6 守门：百分比口径 + 镜头秒数自检")
    try:
        from server import check_pct, check_duration, check_card, cheng_to_pct
    except Exception as e:
        check("导入 check_pct/check_duration/check_card", False, str(e)); return
    check("导入 check_pct/check_duration/check_card", True)

    check("「两成到五成」归一化成 20%到50%", cheng_to_pct("重两成到五成") == "重20%到50%")

    bad = {"序号": 5, "角度": "全剪力墙自重",
           "钩子": ["全剪力墙比常规体系重两成，基础凭什么扛得住"],
           "正文": ["同一栋楼墙体全现浇，整体结构比常规体系重两成到五成。"],
           "封面对句": [], "互动句": "",
           "拍摄方案": {"镜头时长": "3秒 / 8秒 / 5秒", "字幕": "整体比常规结构重 20%–50%"},
           "预估时长": "58秒"}
    r = check_pct(bad)
    check("钩子单值 vs 正文区间 → 报警", bool(r), (r[:40] if r else "未报警"))

    ok = {"序号": 1, "角度": "配筋率",
          "钩子": ["配筋率从1.0%加到1.4%，三类指标只涨7%"],
          "正文": ["最优区间落在1.0%到1.2%。"],
          "封面对句": [], "互动句": "", "拍摄方案": {"镜头时长": "", "字幕": ""},
          "预估时长": "58秒"}
    check("多个单值 + 区间 → 不误报", not check_pct(ok), check_pct(ok)[:40])

    dur_bad = {"预估时长": "58秒", "拍摄方案": {"镜头时长": "7秒 / 7秒 / 7秒 / 7秒 / 7秒"}}
    check("镜头 35秒 vs 标称 58秒 → 报警", bool(check_duration(dur_bad)),
          (check_duration(dur_bad)[:40] or "未报警"))
    dur_ok = {"预估时长": "56秒", "拍摄方案": {"镜头时长": "14秒 / 14秒 / 14秒 / 14秒"}}
    check("镜头 56秒 vs 标称 56秒 → 不报警", not check_duration(dur_ok))

    both = dict(bad, 拍摄方案={"镜头时长": "3秒 / 8秒 / 5秒", "字幕": "8万立方 20%–50%"})
    check("一卡两错 → check_card 返回 2 条", len(check_card(both)) >= 2, str(len(check_card(both))))

    check("没写时长 → 报警", bool(check_duration({"预估时长": "", "拍摄方案": {"镜头时长": "10秒"}})))
    check("写「1分钟」按 60 秒算", not check_duration({"预估时长": "1分钟", "拍摄方案": {"镜头时长": "10秒 / 10秒 / 10秒 / 10秒 / 10秒 / 10秒"}}))



def t7_auth_and_isolation():
    print("T7 登录：认证、授权、隔离、密码不明文")
    anon = new_session()
    st, j = call("/api/history", opener=anon)
    check("没登录读历史被拒 401", st == 401, "code=%s" % st)
    st, j = call("/api/generate", {"material": "x"}, opener=anon)
    check("没登录生成被拒 401", st == 401, "code=%s" % st)

    A, B = new_session(), new_session()
    ua = ensure_account(PROBE_A, A)
    ub = ensure_account(PROBE_B, B)
    check("两个账号各自认得出自己", ua["email"] != ub["email"])
    check("两个人的数据目录不同", ua["id"] != ub["id"])

    # B 知道文件名也读不到 A 的东西——隔离在服务端，不在界面
    st, _ = call("/api/record?name=" + urllib.request.quote("测试用记录.md"), opener=B)
    check("B 读不到 A 的记录（404）", st == 404, "code=%s" % st)

    # 密码错：不给撞库的人探路的信息
    st, j = call("/api/login", {"email": PROBE_A[0], "password": "wrong-password"}, new_session())
    check("密码错 401 且不透露邮箱是否存在",
          st == 401 and j.get("error") == "邮箱或密码不对。", str(j.get("error")))

    st, j = call("/api/register", {"email": "short@probe.local", "password": "123"}, new_session())
    check("短密码注册被拒 400", st == 400, "code=%s" % st)

    # 密码永远不明文：直接翻数据库看
    stored = ""
    try:
        with sqlite3.connect(DB) as conn:
            row = conn.execute("SELECT pwd FROM users WHERE email = ?", (PROBE_A[0],)).fetchone()
            stored = row[0] if row else ""
    except Exception as e:
        stored = "读库失败：%r" % e
    check("数据库里没有明文密码",
          stored.startswith("pbkdf2_sha256$") and PROBE_A[1] not in stored, stored[:24])

    # Cookie 必须 HttpOnly：JS 读不到，XSS 偷不走
    req = urllib.request.Request(
        BASE + "/api/login",
        data=json.dumps({"email": PROBE_A[0], "password": PROBE_A[1]}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        sc = r.headers.get("Set-Cookie", "") or ""
    check("登录 Cookie 带 HttpOnly", "HttpOnly" in sc, sc[:60])

    # 退出后立刻失效
    A2 = new_session()
    ensure_account(PROBE_A, A2)
    call("/api/logout", {}, opener=A2)
    st, _ = call("/api/history", opener=A2)
    check("退出后读历史 401", st == 401, "code=%s" % st)


if __name__ == "__main__":
    ensure_account(PROBE_A, OPENER)   # 后面的用例都以探针甲的身份跑
    t1_input()
    t2_store_and_view()
    t3_guard()
    t4_checker()
    t5_line_split()
    t6_alerts()
    t7_auth_and_isolation()
    if "--full" in sys.argv:
        print("T4 全链路（调真模型，约 2 万 token）")
        st, j = call("/api/generate", {
            "material": "测试素材：玻璃面板最大尺寸 3000×10670mm，单块重约 2.4t。",
            "scene": "吊装那天风大", "numbers": "误差 3 毫米",
            "jargon": "差一毫胶就打不进去", "type": "技术讲解"})
        ok = st == 200 and j.get("ok") and len(j.get("data", {}).get("脚本", [])) == 5
        check("全链路出 5 条", ok, "code=%s" % st)
    print("-" * 40)
    print("通过 %d / 挂 %d" % (len(PASS), len(FAIL)))
    sys.exit(1 if FAIL else 0)
