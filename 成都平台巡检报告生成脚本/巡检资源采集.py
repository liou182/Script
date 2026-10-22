# -*- coding: utf-8 -*-
"""
成都平台巡检 —— Grafana 服务器资源（CPU/内存）采集并生成巡检报告
=================================================================
数据来源：Grafana 仪表盘「linux服务器状态EN」（http://192.168.212.164:3000/）

功能：
  1. 通过 Grafana API（Basic Auth）按标题查找仪表盘，动态提取数据源与
     CPU、内存、磁盘等 PromQL 表达式（仪表盘改版后无需改代码）；
  2. 通过 node_uname_info 的 servername 标签把「显示名称」解析为具体 instance，
     逐台采集 CPU、内存、磁盘等资源占用；
  3. 把结果填入《每周巡检服务记录报告表.docx》模板：
       - 巡检时间单元格 填写 年月日；
       - 每台服务器的「cpu、内存占用比浮动是否正常」结果单元格 填写 CPU/内存数据；
       - 表后按模板样式生成一张资源总览截图（深色表格，参考模板中的图截图）；
  4. 输出《每周巡检服务记录报告表 月-日.docx》到指定目录（在 巡检配置.ini 中配置），
     截图嵌入 docx 后自动删除原图；
  5. 运行过程写入 巡检日志.log，便于事后排查。

用法：
  python 巡检资源采集.py                 # 按 巡检配置.ini 采集并生成巡检表
  python 巡检资源采集.py --list-servers  # 仅列出 Prometheus 里所有 servername（分组名）

依赖：Python 3 + python-docx + pillow（见 requirements.txt）
"""
import base64
import configparser
import datetime
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile

# ---------------------------------------------------------------------------
# 依赖检查：缺少 python-docx / pillow 时给出明确安装指引
# ---------------------------------------------------------------------------
try:
    import docx  # noqa: F401
    from docx import Document
    from docx.shared import Cm
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph
    from PIL import Image, ImageDraw, ImageFont
except ImportError as e:
    print("缺少依赖 %s，请先安装：" % e.name)
    print("  python -m pip install -r requirements.txt")
    sys.exit(2)

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "巡检配置.ini")
LOG_FILE = os.path.join(BASE_DIR, "巡检日志.log")

DEFAULT_CONFIG = {
    "grafana": {
        "url": "http://192.168.212.164:3000",
        "username": "admin",
        "password": "",
        "dashboard": "linux服务器状态EN",
        "interval": "2m",          # 仪表盘 rate 窗口，与仪表盘变量 interval 一致
        "cpu_warn": "85",          # CPU 占用提示阈值(%)，仅作提示
        "mem_warn": "85",          # 内存占用提示阈值(%)，仅作提示
    },
    "servers": {
        # 显示名称 = node_uname_info 中 servername 标签的实际值
        "成都平台web服务器": "成都平台web服务器",
        "成都前置库api服务器": "成都前置库api服务器",
        "成都数据库DB服务器": "成都数据库库DB服务器",
        "成都市高龄": "成都市高龄",
    },
    "output": {
        # 生成的新巡检表输出目录（留空=脚本所在目录）
        "dir": "",
    },
    "template": {
        # 模板文件名（须与脚本在同一目录）
        "文件": "每周巡检服务记录报告表.docx",
        # 服务器显示名称 = 模板表中该服务器所在行的关键字
        "成都平台web服务器": "proxy",
        "成都前置库api服务器": "app",
        "成都数据库DB服务器": "cd-mysql",
        "成都市高龄": "高龄",
    },
}

FALLBACK_EXPRS = {
    "cpu": '(1 - avg(rate(node_cpu_seconds_total{instance=~"$node",mode="idle"}[$interval])) by (instance)) * 100',
    "mem": '(1 - (node_memory_MemAvailable_bytes{instance=~"$node"} / (node_memory_MemTotal_bytes{instance=~"$node"})))* 100',
}

# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
def setup_logging(log_path=LOG_FILE):
    """控制台只显示消息，日志文件记录时间与级别。"""
    logger = logging.getLogger("巡检")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    file_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    console_fmt = logging.Formatter("%(message)s")

    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setLevel(logging.INFO)
    fh.setFormatter(file_fmt)

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(console_fmt)

    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def load_config(path):
    cfg = configparser.ConfigParser()
    cfg.optionxform = str  # 保留配置键大小写（中文显示名称不会被小写）
    for sec, kv in DEFAULT_CONFIG.items():
        cfg.add_section(sec)
        for k, v in kv.items():
            cfg.set(sec, k, str(v))
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                cfg.read_file(f)
        except Exception:
            log.error("读取配置文件失败: %s", path, exc_info=True)
            sys.exit(2)
    return cfg


def http_get_json(url, user, pwd, timeout=30):
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "Authorization": "Basic " + base64.b64encode(("%s:%s" % (user, pwd)).encode("utf-8")).decode("ascii"),
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode("utf-8", "replace")}
    except Exception as e:
        return None, {"error": str(e)}


def prom_query(base, ds_id, user, pwd, query, timeout=40):
    """经 Grafana 数据源代理执行 PromQL 即时查询，返回 result 列表。"""
    q = urllib.parse.quote(query, safe="")
    url = "%s/api/datasources/proxy/%d/api/v1/query?query=%s" % (base, ds_id, q)
    s, data = http_get_json(url, user, pwd, timeout)
    if s != 200:
        raise RuntimeError("Prometheus 查询失败(%s): %s" % (s, data.get("error", data)))
    return data.get("data", {}).get("result", [])


# ---------------------------------------------------------------------------
# 仪表盘解析
# ---------------------------------------------------------------------------
def collect_all_exprs(dashboard):
    exprs = []
    for p in dashboard.get("panels", []):
        for t in p.get("targets", []):
            e = t.get("expr")
            if e:
                exprs.append(e)
    return exprs


def per_node(e):
    return re.search(r'instance=~["\']\$node["\']', e) is not None


def pick_exprs(exprs):
    """从仪表盘所有表达式中挑选需要的指标表达式（优先单机版 instance=~"$node" 形式）。"""
    pool = [e for e in exprs if per_node(e)]

    def pick(must, prefer=(), exclude=(), fallback_key=None):
        cands = [e for e in pool if all(k in e for k in must) and not any(x in e for x in exclude)]
        for e in cands:
            if all(p in e for p in prefer):
                return e
        return cands[0] if cands else FALLBACK_EXPRS.get(fallback_key, "")

    return {
        "cpu": pick(["node_cpu_seconds_total", 'mode="idle"', "rate(", "(1 -"],
                    prefer=["by (instance)"], fallback_key="cpu"),
        "mem": pick(["node_memory_MemAvailable_bytes", "node_memory_MemTotal_bytes"],
                    prefer=["* 100"], fallback_key="mem"),
        "uptime": pick(["node_boot_time_seconds"]),
        "memtotal": pick(["node_memory_MemTotal_bytes"], exclude=["MemAvailable"]),
        "cores": pick(["count(node_cpu_seconds_total", "mode='system'"], exclude=["by (cpu"]),
        "load5": pick(["node_load5"]),
        "disk": pick(["node_filesystem_size_bytes", "node_filesystem_avail_bytes", "*100"],
                     prefer=["mountpoint", "!~"], exclude=["avg(", "$maxmount"]),
    }


def fill_expr(expr, node_instance, interval):
    """把表达式里的 $node / $interval 变量替换为具体值；发现残留变量则报错。"""
    e = re.sub(r'instance=~["\']\$node["\']', 'instance="%s"' % node_instance, expr)
    e = e.replace("$interval", interval)
    e = e.replace("$node", node_instance)
    leftover = re.findall(r"\$\w+", e)
    if leftover:
        raise RuntimeError("表达式含未替换变量 %s: %s" % (leftover, expr))
    return e


def get_dashboard(base, user, pwd, title):
    s, data = http_get_json(base + "/api/search?query=" + urllib.parse.quote(title), user, pwd)
    if s != 200:
        raise RuntimeError("Grafana 仪表盘搜索失败(%s): %s" % (s, data.get("error", data)))
    hits = [d for d in data if title.lower() in (d.get("title") or "").lower()]
    if not hits:
        raise RuntimeError("未找到仪表盘: %s" % title)
    s, data = http_get_json(base + "/api/dashboards/uid/%s" % hits[0]["uid"], user, pwd)
    if s != 200:
        raise RuntimeError("读取仪表盘失败(%s): %s" % (s, data.get("error", data)))
    return data.get("dashboard", {})


def get_datasource_id(base, user, pwd, dashboard):
    """按仪表盘面板引用的数据源 uid，找到 Grafana 数据源的数字 id（用于代理查询）。"""
    ds_uid = dashboard.get("panels", [{}])[0].get("datasource", {}).get("uid")
    if not ds_uid:
        raise RuntimeError("仪表盘未引用数据源")
    s, data = http_get_json(base + "/api/datasources", user, pwd)
    if s != 200:
        raise RuntimeError("读取数据源列表失败(%s): %s" % (s, data.get("error", data)))
    dsrc = next((x for x in data if x.get("uid") == ds_uid), None)
    if not dsrc:
        raise RuntimeError("未找到数据源 uid=%s" % ds_uid)
    return dsrc["id"]


def resolve_instances(base, ds_id, user, pwd, match):
    """按 servername 标签解析 instance：先精确匹配，再包含匹配。"""
    results = prom_query(base, ds_id, user, pwd, 'node_uname_info{servername="%s"}' % match)
    if not results:
        results = prom_query(base, ds_id, user, pwd, 'node_uname_info{servername=~".*%s.*"}' % match)
    out = []
    for r in results:
        m = r.get("metric", {})
        out.append({"instance": m.get("instance"), "nodename": m.get("nodename"),
                    "servername": m.get("servername")})
    return out


def fetch_value(base, ds_id, user, pwd, expr, instance, interval):
    """执行单值查询；表达式为空或查不到数据时返回 None。"""
    if not expr:
        return None
    rows = prom_query(base, ds_id, user, pwd, fill_expr(expr, instance, interval))
    if not rows:
        return None
    return float(rows[0]["value"][1])


# ---------------------------------------------------------------------------
# 生成资源总览截图（深色表格，参考模板中的图截图）
# ---------------------------------------------------------------------------
def format_uptime(seconds):
    if seconds is None:
        return "N/A"
    s = float(seconds)
    if s >= 365 * 86400:
        return "%.2f year" % (s / (365 * 86400))
    if s >= 7 * 86400:
        return "%.2f week" % (s / (7 * 86400))
    if s >= 86400:
        return "%.2f day" % (s / 86400)
    if s >= 3600:
        return "%.2f hour" % (s / 3600)
    return "%.2f min" % (s / 60)


def pct_color(v):
    if v is None:
        return (216, 217, 218)
    if v < 70:
        return (41, 156, 73)     # 绿
    if v < 90:
        return (250, 100, 0)     # 橙
    return (212, 74, 58)         # 红


def render_table_image(rows, out_path):
    BG = (27, 29, 33)
    HEADER_BG = (40, 44, 50)
    GRID = (58, 63, 69)
    TEXT = (216, 217, 218)
    HEADER_TEXT = (206, 208, 210)

    headers = ["节点", "服务器", "运行时长", "总内存", "核心数", "负载5", "CPU", "内存", "磁盘"]
    widths = [130, 470, 210, 200, 130, 170, 190, 190, 190]
    key_map = {"节点": "nodename", "服务器": "servername", "运行时长": "uptime",
               "总内存": "memtotal", "核心数": "cores", "负载5": "load5"}

    def font(size, bold=False):
        names = ("msyhbd.ttc", "msyh.ttc") if bold else ("msyh.ttc",)
        for name in names:
            try:
                return ImageFont.truetype(os.path.join(r"C:\Windows\Fonts", name), size)
            except Exception:
                continue
        try:
            return ImageFont.truetype("simsun.ttc", size)
        except Exception:
            return ImageFont.load_default()

    row_h, head_h, pad = 52, 56, 12
    W = sum(widths) + pad * 2 * len(headers)
    H = head_h + row_h * len(rows) + 4
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    f_head, f_row = font(22, bold=True), font(20)

    x = pad
    for h, w in zip(headers, widths):                      # 表头
        d.rectangle([x, 0, x + w, head_h], fill=HEADER_BG)
        d.text((x + 8, (head_h - 30) // 2), h, font=f_head, fill=HEADER_TEXT)
        x += w + pad * 2

    for ri, row in enumerate(rows):                        # 数据行
        y = head_h + ri * row_h
        d.rectangle([0, y, W, y + row_h], fill=BG if ri % 2 == 0 else (31, 34, 39))
        x = pad
        for ci, (h, w) in enumerate(zip(headers, widths)):
            if ci < 6:
                val, col = row[key_map[h]], TEXT
            else:
                val, col = row[h], pct_color(row["raw"][h])
            d.text((x + 8, y + (row_h - 28) // 2), val, font=f_row, fill=col)
            x += w + pad * 2

    x = pad                                              # 网格线
    for w in widths:
        d.line([x, 0, x, H], fill=GRID)
        x += w + pad * 2
    for y in [head_h] + [head_h + (ri + 1) * row_h for ri in range(len(rows))]:
        d.line([0, y, W, y], fill=GRID)
    d.line([W - 1, 0, W - 1, H], fill=GRID)

    img.save(out_path, "PNG")


# ---------------------------------------------------------------------------
# 生成巡检表 docx
# ---------------------------------------------------------------------------
def patch_docx(src, dst):
    """复制模板并移除失效图片引用（rId4 -> NULL），保证 python-docx 可打开。"""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "word/document.xml":
                xml = data.decode("utf-8")
                xml = re.sub(r'<w:drawing>.*?r:embed="rId4".*?</w:drawing>', "", xml, flags=re.S)
                data = xml.encode("utf-8")
            elif item.filename == "word/_rels/document.xml.rels":
                rels = data.decode("utf-8")
                rels = re.sub(r'<Relationship[^>]*Id="rId4"[^>]*/>', "", rels)
                data = rels.encode("utf-8")
            zout.writestr(item, data)


def tc_text(tc):
    """取单元格 tc 的纯文本。"""
    return "".join(n.text or "" for n in tc.iter(W + "t"))


def make_text_run(text, size_half_pt=24):
    """构造一个仿宋 run（size 单位为半磅，24=12pt）。"""
    r = OxmlElement("w:r")
    rPr = OxmlElement("w:rPr")
    rf = OxmlElement("w:rFonts")
    for a in ("w:ascii", "w:hAnsi", "w:eastAsia"):
        rf.set(qn(a), "仿宋")
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), str(size_half_pt))
    szCs = OxmlElement("w:szCs")
    szCs.set(qn("w:val"), str(size_half_pt))
    rPr.append(rf)
    rPr.append(sz)
    rPr.append(szCs)
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = text
    r.append(rPr)
    r.append(t)
    return r


def set_tc_text(tc, text):
    """清空单元格所有 run 并写入 text（用于巡检时间等无复选框的单元格）。"""
    for p in tc.findall(W + "p"):
        for r in p.findall(W + "r"):
            p.remove(r)
    p = tc.find(W + "p")
    if p is None:
        p = OxmlElement("w:p")
        tc.append(p)
    p.append(make_text_run(text))


def set_cpu_tc(tc, text):
    """把 CPU/内存 文本写入结果单元格，并在数据后追加一个换行：
    - 已有 "CPU:" 文本时原地更新（兼容未清空的旧模板）；
    - 没有时在最前面插入新 run；
    - 换行后，后面的 ■正常 □不正常 复选框显示在下一行。
    """
    for p in tc.iter(W + "p"):
        for r in p.findall(W + "r"):
            rt = "".join(n.text or "" for n in r.iter(W + "t"))
            if "CPU:" in rt:
                for t in list(r.findall(W + "t")):
                    r.remove(t)
                t = OxmlElement("w:t")
                t.set(qn("xml:space"), "preserve")
                t.text = text
                r.insert(1 if r.find(W + "rPr") is not None else 0, t)
                # 去重后追加换行
                for br in list(r.findall(W + "br")):
                    r.remove(br)
                r.append(OxmlElement("w:br"))
                return
    p = tc.find(W + "p")
    if p is None:
        p = OxmlElement("w:p")
        tc.append(p)
    first = p.find(W + "r")
    new_run = make_text_run(text)
    new_run.append(OxmlElement("w:br"))
    if first is not None:
        first.addprevious(new_run)
    else:
        p.append(new_run)


def fill_docx(template_path, output_path, date_str, cpu_rows, template_map, image_path):
    """cpu_rows: {显示名称: {"cpu": "25.20%", "mem": "44.22%"}}；返回是否嵌入截图。"""
    tmp = output_path + ".tmp.docx"
    embedded = False
    try:
        patch_docx(template_path, tmp)
        doc = Document(tmp)
        table = doc.tables[0]

        # 1) 巡检时间单元格：定位"巡检时间"标签右边一格（按位置，不依赖旧日期内容）
        for row in table.rows:
            tcs = row._tr.tc_lst
            for i, tc in enumerate(tcs):
                if tc_text(tc).strip() == "巡检时间" and i + 1 < len(tcs):
                    set_tc_text(tcs[i + 1], date_str)
                    log.info("已填写巡检时间: %s", date_str)
                    break
            else:
                continue
            break
        else:
            log.warning("模板中未找到「巡检时间」标签，巡检时间未填写")

        # 2) 每台服务器 CPU/内存 结果单元格：
        #    定位"cpu、内存占用比浮动是否正常"标签右边一格（按位置，不依赖旧 CPU 内容）
        for disp, data in cpu_rows.items():
            keyword = template_map.get(disp)
            if not keyword:
                log.warning("配置缺少 [template] %s 的行关键字，跳过", disp)
                continue
            new_text = "CPU:%s 内存：%s" % (data["cpu"], data["mem"])
            matched = False
            for row in table.rows:
                tcs = row._tr.tc_lst
                for i, tc in enumerate(tcs):
                    if "cpu、内存占用比浮动是否正常" in tc_text(tc) and i + 1 < len(tcs):
                        if any(keyword in tc_text(t) for t in tcs):
                            set_cpu_tc(tcs[i + 1], new_text)
                            matched = True
                            break
                if matched:
                    break
            if not matched:
                log.warning("模板中未找到 %s（关键字 %s）对应的 CPU 行", disp, keyword)

        # 3) 表后插入资源总览截图：
        #    模板有图片 → 在原位置替换；模板无图片（已删除）→ 直接在表格后新起一行插入
        if image_path and os.path.exists(image_path):
            drawing_para = None
            for pel in doc.element.body.iter():
                if pel.tag.endswith("}p") and "w:drawing" in pel.xml:
                    drawing_para = pel
                    break
            if drawing_para is not None:
                para = Paragraph(drawing_para, doc)
                para.clear()
                para.add_run().add_picture(image_path, width=Cm(18.4))
                embedded = True
            else:
                new_p = OxmlElement("w:p")
                table._tbl.addnext(new_p)
                Paragraph(new_p, doc).add_run().add_picture(image_path, width=Cm(18.4))
                embedded = True
                log.info("模板中无图片，已在表格后新行插入截图")
        if not embedded:
            log.warning("截图未嵌入（图片文件不存在或无模板）: %s", image_path)

        doc.save(output_path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                log.warning("临时文件清理失败: %s", tmp)
    return embedded


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    global log
    log = setup_logging()
    log.info("=" * 60)
    log.info("巡检开始")
    try:
        cfg = load_config(CONFIG_FILE)
        base = cfg.get("grafana", "url").rstrip("/")
        user = cfg.get("grafana", "username")
        pwd = cfg.get("grafana", "password")
        title = cfg.get("grafana", "dashboard")
        interval = cfg.get("grafana", "interval") or "2m"
        cpu_warn = float(cfg.get("grafana", "cpu_warn"))
        mem_warn = float(cfg.get("grafana", "mem_warn"))
        servers = dict(cfg.items("servers"))
        out_dir = (cfg.get("output", "dir") or BASE_DIR).strip()
        template_name = cfg.get("template", "文件")
        template_map = {k: v for k, v in cfg.items("template") if k != "文件"}
        template_path = os.path.join(BASE_DIR, template_name)

        if not pwd:
            log.error("错误：请在 %s 中配置 Grafana 账号密码（password=）。", CONFIG_FILE)
            sys.exit(2)
        if not os.path.exists(template_path):
            log.error("错误：模板文件不存在: %s", template_path)
            sys.exit(2)
        os.makedirs(out_dir, exist_ok=True)

        # 可选：列出所有 servername 分组
        if "--list-servers" in sys.argv:
            dash = get_dashboard(base, user, pwd, title)
            ds_id = get_datasource_id(base, user, pwd, dash)
            rows = prom_query(base, ds_id, user, pwd, "node_uname_info")
            log.info("全部 servername 分组：")
            for r in sorted(rows, key=lambda x: x.get("metric", {}).get("servername") or ""):
                m = r["metric"]
                log.info("  servername=%-24s instance=%-22s nodename=%s",
                         m.get("servername"), m.get("instance"), m.get("nodename"))
            return

        # 1) 读取仪表盘并提取查询表达式
        log.info("读取仪表盘「%s」...", title)
        dash = get_dashboard(base, user, pwd, title)
        ds_id = get_datasource_id(base, user, pwd, dash)
        exprs = pick_exprs(collect_all_exprs(dash))
        for k in ("cpu", "mem", "uptime", "memtotal", "cores", "load5", "disk"):
            if not exprs.get(k):
                log.warning("%s 表达式未找到，将跳过该指标", k)

        # 2) 逐台采集
        now = datetime.datetime.now()
        date_str = "%d年%d月%d日" % (now.year, now.month, now.day)
        cpu_rows, img_rows = {}, []
        log.info("%-4s %-20s %-24s %-8s %-10s %s",
                 "序号", "服务器", "实例(节点)", "CPU", "内存", "结果")
        for idx, (disp, match) in enumerate(servers.items(), 1):
            try:
                insts = resolve_instances(base, ds_id, user, pwd, match)
                if not insts:
                    log.warning("%-4d %-20s 未找到匹配的 servername=%s，请用 --list-servers 核对",
                                idx, disp, match)
                    cpu_rows[disp] = {"cpu": "N/A", "mem": "N/A"}
                    continue
                inst = insts[0]
                cpu = fetch_value(base, ds_id, user, pwd, exprs["cpu"], inst["instance"], interval)
                mem = fetch_value(base, ds_id, user, pwd, exprs["mem"], inst["instance"], interval)
                cpu_s = ("%.2f%%" % cpu) if cpu is not None else "N/A"
                mem_s = ("%.2f%%" % mem) if mem is not None else "N/A"
                status = "正常" if (cpu is not None and mem is not None
                                    and cpu < cpu_warn and mem < mem_warn) else "偏高/无数据"
                cpu_rows[disp] = {"cpu": cpu_s, "mem": mem_s}
                log.info("%-4d %-20s %-24s %-8s %-10s CPU:%s 内存：%s",
                         idx, disp, "%s(%s)" % (inst["instance"], inst.get("nodename")),
                         cpu_s, mem_s, cpu_s, mem_s)

                # 总览截图所需数据（表达式缺失的指标按 None 处理）
                uptime = fetch_value(base, ds_id, user, pwd, exprs["uptime"], inst["instance"], interval)
                memtotal = fetch_value(base, ds_id, user, pwd, exprs["memtotal"], inst["instance"], interval)
                cores = fetch_value(base, ds_id, user, pwd, exprs["cores"], inst["instance"], interval)
                load5 = fetch_value(base, ds_id, user, pwd, exprs["load5"], inst["instance"], interval)
                disk = fetch_value(base, ds_id, user, pwd, exprs["disk"], inst["instance"], interval)
                img_rows.append({
                    "nodename": inst.get("nodename") or "",
                    "servername": inst.get("servername") or disp,
                    "uptime": format_uptime(uptime),
                    "memtotal": ("%.2f GiB" % (memtotal / 1024 ** 3)) if memtotal else "N/A",
                    "cores": ("%d" % cores) if cores else "N/A",
                    "load5": ("%.2f" % load5) if load5 is not None else "N/A",
                    "CPU": cpu_s, "内存": mem_s,
                    "磁盘": ("%.2f%%" % disk) if disk is not None else "N/A",
                    "raw": {"CPU": cpu, "内存": mem, "磁盘": disk},
                })
            except Exception:
                log.exception("%-4d %-20s 采集失败", idx, disp)
                cpu_rows[disp] = {"cpu": "N/A", "mem": "N/A"}

        # 3) 生成资源总览截图
        png_path = os.path.join(BASE_DIR, "巡检截图_%s.png" % now.strftime("%Y%m%d_%H%M%S"))
        if img_rows:
            render_table_image(img_rows, png_path)
            log.info("已生成总览截图: %s", png_path)
        else:
            log.warning("无采集数据，跳过截图生成")

        # 4) 生成巡检表 docx，截图嵌入后删除原图
        out_name = "每周巡检服务记录报告表 %02d-%02d.docx" % (now.month, now.day)
        out_path = os.path.join(out_dir, out_name)
        embedded = fill_docx(template_path, out_path, date_str, cpu_rows, template_map, png_path)
        log.info("已生成巡检表: %s（巡检时间 %s）", out_path, date_str)
        if embedded and os.path.exists(png_path):
            os.remove(png_path)
            log.info("截图已嵌入巡检表并删除原图: %s", png_path)
        elif os.path.exists(png_path):
            log.warning("截图未嵌入，保留原图: %s", png_path)
        log.info("巡检结束（日志：%s）", LOG_FILE)
    except Exception:
        log.exception("巡检失败")
        print("巡检失败，详见日志：%s" % LOG_FILE)
        sys.exit(1)


if __name__ == "__main__":
    log = logging.getLogger("巡检")
    main()
