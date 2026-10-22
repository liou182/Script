# -*- coding: utf-8 -*-
"""
成都平台月报生成 —— 《月报-市民政养老平台运维报告.docx》→《X月市民政养老平台运维报告.docx》
=====================================================================================
功能：
  1. 读取《月报-市民政养老平台运维报告.docx》模板；
  2. 更新年月日：
       - 报告期间（如 2026-09-01~2026-09-30）→ 本次报告月份（自动从运维记录编号推导，
         如 202610-01 → 2026年10月，结束日期取当月最后一天）；
       - 封面日期（如 2026年09月30日）→ 运行当天（可用配置覆盖）；
       - 全文（封面、章节标题、目录缓存）同步替换；
  3. 更新「服务器主要运行指标」表：从 Grafana 仪表盘「linux服务器状态EN」采集
     4 台服务器的 运行时间/CPU/内存/磁盘 并填入；Grafana 不可用或某项无数据时
     保留模板原值并在日志中提示；
  4. 重建「高龄工作内容 / 养老工作内容」章节：内容来源《成都高龄系统每月运维工作记录.docx》
     与《成都养老平台每月运维工作记录.docx》，逐条复制记录表（含运维内容截图），
     输出到可配置目录（巡检配置.ini 的 [output] dir）。

用法：
  python 月报生成.py

依赖：Python 3 + python-docx（见 requirements.txt）；
     需与 巡检资源采集.py 同目录（复用其 Grafana 查询模块）。
"""
import calendar
import configparser
import copy
import datetime
import importlib.util
import io
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# 常用正则（编译复用，避免每次匹配重复编译）
REC_FULL_ID = re.compile(r"\d{6}-\d{2}")
REC_HEAD_ID = re.compile(r"(\d{4})(\d{2})-\d{2}")
PERIOD_RE = re.compile(r"(\d{4})-(\d{2})-\d{2}")
DATE_CN_RE = re.compile(r"\d{4}年\d{2}月\d{2}日")
TOC_BM_RE = re.compile(r"_Toc[A-Za-z0-9]+")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "巡检配置.ini")
LOG_FILE = os.path.join(BASE_DIR, "月报日志.log")

log = logging.getLogger("月报")

# ---------------------------------------------------------------------------
# 依赖检查
# ---------------------------------------------------------------------------
try:
    import docx  # noqa: F401
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.shared import Cm
except ImportError as e:
    print("缺少依赖 %s，请先安装：" % e.name)
    print("  python -m pip install -r requirements.txt")
    sys.exit(2)


def load_jx():
    """加载同目录的 巡检资源采集.py（复用 Grafana 查询函数，避免重复代码）。"""
    p = os.path.join(BASE_DIR, "巡检资源采集.py")
    if not os.path.exists(p):
        raise RuntimeError("未找到 巡检资源采集.py（须与 月报生成.py 同目录）")
    try:
        spec = importlib.util.spec_from_file_location("xunjian_jiancha", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        raise RuntimeError("加载 巡检资源采集.py 失败（%s），请检查其依赖是否完整" % e) from e


jx = load_jx()

DEFAULT_MONTHLY = {
    # 月报模板文件名（须与脚本同一目录）
    "template": "月报-市民政养老平台运维报告.docx",
    # 运维工作记录文件（高龄 / 养老，须与脚本同一目录）
    "高龄记录": "成都高龄系统每月运维工作记录.docx",
    "养老记录": "成都养老平台每月运维工作记录.docx",
    # 输出文件名模板（{month}=阿拉伯数字月份，如 10）
    "输出名称": "{month}月市民政养老平台运维报告.docx",
    # 报告期间，留空=自动（从记录编号推导，否则取当前月）
    "period": "",
    # 封面日期（如 2026年10月22日），留空=运行当天
    "report_date": "",
}

# 「服务器主要运行指标」表：列头关键字 -> 节点名（nodename）
METRICS_COLS = {"Proxy服务器": "proxy", "db服务器": "db",
                "养老应用服务器": "app", "高龄应用服务器": "gaoling"}
# 行标签 -> (指标键, 格式化方式：uptime 用 format_uptime，pct 用百分比)
METRICS_ROWS = {"系统运行时间": ("uptime", "uptime"),
                "服务器CPU 使用情况": ("cpu", "pct"),
                "服务器内存使用情况": ("mem", "pct"),
                "最大数据磁盘使用率": ("disk", "pct")}


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
def setup_logging():
    logger = logging.getLogger("月报")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S"))
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(fh)
    logger.addHandler(ch)
    return logger


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def load_config(path):
    cfg = configparser.ConfigParser()
    cfg.optionxform = str
    for sec, kv in jx.DEFAULT_CONFIG.items():
        cfg.add_section(sec)
        for k, v in kv.items():
            cfg.set(sec, k, str(v))
    cfg.add_section("monthly")
    for k, v in DEFAULT_MONTHLY.items():
        cfg.set("monthly", k, v)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig") as f:
            cfg.read_file(f)
    return cfg


# ---------------------------------------------------------------------------
# OOXML 小工具
# ---------------------------------------------------------------------------
def para_text(p):
    return "".join(n.text or "" for n in p.iter(W + "t"))


def set_para_text(p, text):
    """整段换文本：保留首个 run 的格式，移除其余 run，替换 w:t。"""
    runs = p.findall(W + "r")
    if runs:
        first = runs[0]
        for r in runs[1:]:
            p.remove(r)
        rpr = first.find(W + "rPr")
        for t in list(first.findall(W + "t")):
            first.remove(t)
        t = OxmlElement("w:t")
        t.set(qn("xml:space"), "preserve")
        t.text = text
        if rpr is not None:
            rpr.addnext(t)
        else:
            first.insert(0, t)
        return
    r = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = text
    r.append(t)
    p.append(r)


def set_cell_value(tc, text):
    """改单元格文本：复用段落整段换文本逻辑（保留首段首个 run 格式）。"""
    p = tc.find(W + "p")
    if p is None:
        p = OxmlElement("w:p")
        tc.append(p)
    set_para_text(p, text)


# ---------------------------------------------------------------------------
# 记录文档解析
# ---------------------------------------------------------------------------
def table_info(tbl):
    """取记录表的关键字段：编号 / 运维类型（非空才认为是有效记录）。"""
    idv = ""
    typ = ""
    for tc in tbl._tbl.iter(W + "tc"):
        txt = para_text(tc).strip()
        if re.fullmatch(r"\d{6}-\d{2}", txt):
            idv = txt
        if txt == "运维类型":
            nxt = tc.getnext()
            if nxt is not None:
                typ = para_text(nxt).strip()
    return idv, typ


def parse_records(path, year, month):
    """返回 [{id, tbl_el}]：只收录 编号前缀=报告月份 且 运维类型 非空的记录表。"""
    prefix = "%04d%02d" % (year, month)
    doc = Document(path)
    out = []
    for tbl in doc.tables:
        idv, typ = table_info(tbl)
        if idv.startswith(prefix) and typ:
            out.append({"id": idv, "tbl": tbl._tbl})
    return out


def detect_report_month(gao_path, yang_path):
    """从记录文档中第一条有效记录的编号推导报告年月；均无效时取当前月。"""
    for p in (gao_path, yang_path):
        try:
            doc = Document(p)
        except Exception:
            continue
        for tbl in doc.tables:
            idv, typ = table_info(tbl)
            m = re.fullmatch(r"(\d{4})(\d{2})-\d{2}", idv)
            if m and typ:
                return int(m.group(1)), int(m.group(2))
    now = datetime.datetime.now()
    log.warning("记录文档中未找到有效记录，报告月份取当前月 %04d-%02d", now.year, now.month)
    return now.year, now.month


def import_table(dst_doc, src_doc, tbl_el):
    """深拷贝记录表到目标文档，并把表内图片关系一并导入目标包。"""
    new_tbl = copy.deepcopy(tbl_el)
    for blip in new_tbl.iter(qn("a:blip")):
        rid = blip.get(qn("r:embed"))
        if not rid:
            continue
        try:
            src_part = src_doc.part.related_parts[rid]
        except KeyError:
            log.warning("记录表内图片引用 rId=%s 不存在，已跳过该图片", rid)
            continue
        res = dst_doc.part.get_or_add_image(io.BytesIO(src_part.blob))
        if isinstance(res, tuple):
            # python-docx 1.x：返回 (rId, image)，关系已建立
            new_rid = res[0]
        else:
            # 旧版 python-docx：返回图片部件，需手动建立关系
            new_rid = dst_doc.part.relate_to(res, RT.IMAGE)
        blip.set(qn("r:embed"), new_rid)
    return new_tbl


# ---------------------------------------------------------------------------
# Grafana 指标采集（复用 巡检资源采集.py 的查询逻辑）
# ---------------------------------------------------------------------------
def fetch_metrics(base, user, pwd, title, interval, servers):
    """返回 {nodename: {"uptime":秒, "cpu":%, "mem":%, "disk":%,
    "memtotal":字节, "cores":个, "load5":值}}；查不到的指标为 None。"""
    dash = jx.get_dashboard(base, user, pwd, title)
    ds_id = jx.get_datasource_id(base, user, pwd, dash)
    exprs = jx.pick_exprs(jx.collect_all_exprs(dash))
    out = {}
    for disp, sname in servers.items():
        insts = jx.resolve_instances(base, ds_id, user, pwd, sname)
        if not insts:
            log.warning("未找到 servername=%s（%s），该服务器指标保留模板原值", sname, disp)
            continue
        inst = insts[0]
        rec = {"uptime": None, "cpu": None, "mem": None, "disk": None,
               "memtotal": None, "cores": None, "load5": None, "servername": disp}
        for key in rec:
            if key == "servername":
                continue
            rec[key] = jx.fetch_value(base, ds_id, user, pwd, exprs.get(key, ""), inst["instance"], interval)
        nodename = inst.get("nodename") or ""
        out[nodename] = rec
        log.info("Grafana %s(%s): 运行时长=%s CPU=%s 内存=%s 磁盘=%s",
                 nodename, inst["instance"],
                 jx.format_uptime(rec["uptime"]) if rec["uptime"] is not None else "N/A",
                 "%.2f%%" % rec["cpu"] if rec["cpu"] is not None else "N/A",
                 "%.2f%%" % rec["mem"] if rec["mem"] is not None else "N/A",
                 "%.2f%%" % rec["disk"] if rec["disk"] is not None else "N/A")
    return out


def render_monitor_image(metrics, png_path):
    """按 巡检资源采集.py 同款深色表格样式生成服务器资源总览截图（Pillow 绘制）。
    metrics: {nodename: rec}，rec 含 uptime/cpu/mem/disk/memtotal/cores/load5/servername。"""
    img_rows = []
    for nodename, rec in metrics.items():
        cpu = rec.get("cpu")
        mem = rec.get("mem")
        disk = rec.get("disk")
        memtotal = rec.get("memtotal")
        cores = rec.get("cores")
        load5 = rec.get("load5")
        img_rows.append({
            "nodename": nodename or "",
            "servername": rec.get("servername") or nodename or "",
            "uptime": jx.format_uptime(rec.get("uptime")),
            "memtotal": ("%.2f GiB" % (memtotal / 1024 ** 3)) if memtotal is not None else "N/A",
            "cores": ("%d" % cores) if cores is not None else "N/A",
            "load5": ("%.2f" % load5) if load5 is not None else "N/A",
            "CPU": ("%.2f%%" % cpu) if cpu is not None else "N/A",
            "内存": ("%.2f%%" % mem) if mem is not None else "N/A",
            "磁盘": ("%.2f%%" % disk) if disk is not None else "N/A",
            "raw": {"CPU": cpu, "内存": mem, "磁盘": disk},
        })
    if not img_rows:
        return False
    jx.render_table_image(img_rows, png_path)
    return True


def embed_monitor_image(doc, png_path):
    """指标表区域监控截图：优先复用指标表前最近的带图段（原位替换）或空段（放入图片），
    使截图紧跟「服务器主要运行指标」标题、前方不留空行；均无可用段时才在表前新建段落。
    返回是否嵌入成功。"""
    from docx.text.paragraph import Paragraph
    body = doc.element.body
    # 指标表（正文第一个表格）前最近的带图段/空段 → 原位替换或放入
    tbl = doc.tables[0]._tbl
    anchor = None
    for pel in tbl.itersiblings(preceding=True):
        if pel.tag == W + "p":
            if pel.find(".//" + W + "drawing") is not None:
                anchor = pel
                break
            if anchor is None and not para_text(pel).strip():
                anchor = pel
                break
    if anchor is None:
        # 指标表前无可用段落 → 表前新建段落插入
        new_p = OxmlElement("w:p")
        tbl.addprevious(new_p)
        anchor = new_p
        log.info("指标表前无可用段落，已新建段落插入监控截图")
    elif anchor.find(".//" + W + "drawing") is not None:
        Paragraph(anchor, doc).clear()
        log.info("指标表区域旧图已原位替换为最新监控截图")
    else:
        log.info("已复用指标表前空段插入监控截图")
    Paragraph(anchor, doc).add_run().add_picture(png_path, width=Cm(18.4))
    return True


def fill_metrics_table(table, metrics):
    """按列头关键字(节点)与行标签定位，填入 运行时间/CPU/内存/磁盘。"""
    rows = table.rows
    headers = [para_text(t) for t in rows[0]._tr.tc_lst]
    col_nodes = []
    for h in headers[1:]:
        col_nodes.append(next((nn for kw, nn in METRICS_COLS.items() if kw in h), None))
    filled = 0
    for row in rows[1:]:
        tcs = row._tr.tc_lst
        label = para_text(tcs[0]).strip()
        if label not in METRICS_ROWS:
            continue
        key, kind = METRICS_ROWS[label]
        for ci, node in enumerate(col_nodes):
            if not node or ci + 1 >= len(tcs):
                continue
            v = metrics.get(node, {}).get(key)
            if v is None:
                log.warning("指标「%s」(%s) 无数据，该格保留模板原值", label, node)
                continue
            text = jx.format_uptime(v) if kind == "uptime" else "%.2f%%" % v
            set_cell_value(tcs[ci + 1], text)
            filled += 1
    log.info("服务器主要运行指标表已更新 %d 格", filled)


# ---------------------------------------------------------------------------
# 日期 / 期间替换
# ---------------------------------------------------------------------------
def find_old(body):
    all_text = "".join(n.text or "" for n in body.iter(W + "t"))
    m1 = re.search(r"\d{4}-\d{2}-\d{2}~\d{4}-\d{2}-\d{2}", all_text)
    m2 = re.search(r"\d{4}年\d{2}月\d{2}日", all_text)
    return (m1.group(0) if m1 else None), (m2.group(0) if m2 else None)


def replace_texts_global(body, pairs):
    """全文替换（含表内/目录缓存）；若某段因 run 拆分未替换干净，再按段落整体兜底。"""
    for t in body.iter(W + "t"):
        s = t.text or ""
        for old, new in pairs:
            if old in s:
                s = s.replace(old, new)
        if s != (t.text or ""):
            t.text = s
    # 段落级兜底：body 直接子节点的普通段落（不含域、不含图），段内仍有旧串则整段重写
    for ch in list(body):
        if ch.tag != W + "p":
            continue
        if ch.find(".//" + W + "drawing") is not None:
            continue
        if ch.find(".//" + W + "instrText") is not None or ch.find(".//" + W + "fldChar") is not None:
            continue
        txt = para_text(ch)
        new_txt = txt
        for old, new in pairs:
            if old in new_txt:
                new_txt = new_txt.replace(old, new)
        if new_txt != txt:
            set_para_text(ch, new_txt)


# ---------------------------------------------------------------------------
# 章节重建（删除旧记录，插入新记录：标题段 + 记录表 + 空段）
# ---------------------------------------------------------------------------
def find_spacer(els):
    """在给定元素列表中找第一个空段落（作新记录表后的间隔段样式源）。"""
    for e in els:
        if e.tag == W + "p" and not para_text(e).strip():
            return e
    return None


def find_record_heading(children):
    """全文档兜底：找任意一条记录标题段（文本形如 202610-01）作样式源。"""
    for ch in children:
        if ch.tag == W + "p":
            if re.fullmatch(r"\d{6}-\d{2}", para_text(ch).strip()):
                return ch
    return None


# w:rPr 子元素规范顺序（ECMA-376，插入字体/字号用）
RPR_ORDER = ["rFonts", "b", "bCs", "i", "iCs", "caps", "smallCaps", "strike", "dstrike",
             "outline", "shadow", "emboss", "imprint", "noProof", "snapToGrid", "vanish",
             "webHidden", "color", "spacing", "w", "kern", "position", "sz", "szCs",
             "highlight", "u", "effect", "bdr", "shd", "fitText", "vertAlign", "rtl",
             "cs", "em", "lang", "eastAsianLayout", "specVanish", "oMath"]


def rpr_insert(el, parent):
    """按规范顺序把 el 插入到 parent(rPr) 中。"""
    short = el.tag.split("}")[-1]
    idx = RPR_ORDER.index(short) if short in RPR_ORDER else len(RPR_ORDER)
    for child in parent:
        cs = child.tag.split("}")[-1]
        ci = RPR_ORDER.index(cs) if cs in RPR_ORDER else len(RPR_ORDER)
        if ci > idx:
            child.addprevious(el)
            return
    parent.append(el)


def ensure_pstyle(p, val):
    """确保段落有 pStyle（w:pPr 首位），并设置为 val；无 pPr 时创建。"""
    ppr = p.find(W + "pPr")
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        p.insert(0, ppr)
    ps = ppr.find(W + "pStyle")
    if ps is None:
        ps = OxmlElement("w:pStyle")
        ppr.insert(0, ps)
    ps.set(qn("w:val"), val)
    return ppr


def set_outline_level(p, lvl):
    """给段落设置大纲级别（outlineLvl，目录域按大纲级别收集条目）：
    章节标题=0（目录一级）、记录标题=1（目录二级，与 redis/nginx 同级）。
    只动 outlineLvl，不改动段落样式。"""
    ppr = p.find(W + "pPr")
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        p.insert(0, ppr)
    ol = ppr.find(W + "outlineLvl")
    if ol is None:
        ol = OxmlElement("w:outlineLvl")
        # outlineLvl 在 pPr 中靠后（jc 之后、rPr 之前），直接追加安全
        ppr.append(ol)
    ol.set(qn("w:val"), str(lvl))


def make_default_heading():
    """模板章节无内容且全文找不到记录标题样式源时，创建规范的记录标题段：
    仿宋 12pt 加粗（比章节标题小、与记录表字体统一），文本稍后由 set_para_text 写入。
    带大纲级别 1（目录二级，与 redis/nginx 同级，保证目录域刷新时可读取）。"""
    p = OxmlElement("w:p")
    ppr = OxmlElement("w:pPr")
    ps = OxmlElement("w:pStyle")
    ps.set(qn("w:val"), "3")
    ppr.append(ps)
    ol = OxmlElement("w:outlineLvl")
    ol.set(qn("w:val"), "1")
    ppr.append(ol)
    p.append(ppr)
    r = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    rf = OxmlElement("w:rFonts")
    for a in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rf.set(qn(a), "仿宋")
    rpr_insert(rf, rpr)
    b = OxmlElement("w:b")
    rpr_insert(b, rpr)
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), "24")
    rpr_insert(sz, rpr)
    szcs = OxmlElement("w:szCs")
    szcs.set(qn("w:val"), "24")
    rpr_insert(szcs, rpr)
    r.append(rpr)
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = ""
    r.append(t)
    p.append(r)
    return p


def unify_table_font(tbl):
    """把记录表所有文字统一为 仿宋 10.5pt（sz=21），保留原有加粗状态。"""
    for r in tbl.iter(W + "r"):
        rpr = r.find(W + "rPr")
        if rpr is None:
            rpr = OxmlElement("w:rPr")
            r.insert(0, rpr)
        rf = rpr.find(W + "rFonts")
        if rf is None:
            rf = OxmlElement("w:rFonts")
            rpr_insert(rf, rpr)
        for a in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
            rf.set(qn(a), "仿宋")
        for tag in ("w:sz", "w:szCs"):
            e = rpr.find(W + tag)
            if e is None:
                e = OxmlElement(tag)
                rpr_insert(e, rpr)
            e.set(qn("w:val"), "21")


def renumber_doc_ids(doc):
    """导入的记录表/监控截图复制了源文档的图片与书签 id，可能与正文冲突。
    将正文全部 wp:docPr 重新编号为全局唯一；重复书签按 id 配对重新编号
    （每个 bookmarkEnd 只绑定一次，避免多 start 抢同一 end）。"""
    body = doc.element.body
    # 1) 图片对象 id 全局唯一
    for i, e in enumerate(body.iter(qn("wp:docPr")), start=1):
        e.set("id", str(i))
    # 2) 重复书签（导入记录表复制的 _Toc 等）重新编号
    starts = list(body.iter(qn("w:bookmarkStart")))
    ids = [int(e.get(qn("w:id"))) for e in starts if e.get(qn("w:id"))]
    dup = {i for i, c in Counter(ids).items() if c > 1} if ids else set()
    if not dup:
        return True
    ends = list(body.iter(qn("w:bookmarkEnd")))
    # 记录每个 end 的 id 是否已被占用（同 id 多 end 只配对一次）
    used_end = set()
    next_id = max(ids) + 1
    for s in starts:
        old = s.get(qn("w:id"))
        if old is None or int(old) not in dup:
            continue
        new_id = str(next_id)
        next_id += 1
        s.set(qn("w:id"), new_id)
        for en in ends:
            if en.get(qn("w:id")) == old and id(en) not in used_end:
                en.set(qn("w:id"), new_id)
                used_end.add(id(en))
                break
    return True


def add_toc_bookmark(p, name):
    """给记录标题段加 _Toc 书签（id 暂为 0，保存前由 renumber_doc_ids 统一编号），
    使目录缓存条目的 HYPERLINK/PAGEREF 有可用锚点。"""
    start = OxmlElement("w:bookmarkStart")
    start.set(qn("w:id"), "0")
    start.set(qn("w:name"), name)
    end = OxmlElement("w:bookmarkEnd")
    end.set(qn("w:id"), "0")
    p.insert(1, start)  # pPr 之后
    p.append(end)


def add_keep_next(p):
    """给段落加 keepNext：与下一段（记录表）保持同页，避免标题孤悬在页底。"""
    ppr = p.find(W + "pPr")
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        p.insert(0, ppr)
    kn = ppr.find(W + "keepNext")
    if kn is None:
        kn = OxmlElement("w:keepNext")
        first = ppr[0] if len(ppr) else None
        if first is not None and first.tag == W + "pStyle":
            first.addnext(kn)
        else:
            ppr.insert(0, kn)


def rebuild_section(body, header_el, records, heading_tpl, spacer_tpl,
                    unify_font=True, bm_start=0):
    anchor = header_el
    for i, rec in enumerate(records):
        hp = copy.deepcopy(heading_tpl) if heading_tpl is not None else OxmlElement("w:p")
        set_para_text(hp, rec["id"])
        # 记录标题必须带大纲级别 1：目录域刷新时按 outlineLvl 收集，
        # 与 redis/nginx（outlineLvl=1）同级显示为二级目录条目
        set_outline_level(hp, 1)
        add_keep_next(hp)
        add_toc_bookmark(hp, "_TocYuebao%03d" % (bm_start + i))
        sp = copy.deepcopy(spacer_tpl) if spacer_tpl is not None else OxmlElement("w:p")
        if unify_font:
            unify_table_font(rec["tbl"])
        anchor.addnext(hp)
        hp.addnext(rec["tbl"])
        rec["tbl"].addnext(sp)
        anchor = sp


# w:settings 子元素的 OOXML 模式顺序（ECMA-376，用于把 updateFields 插到合法位置）
SETTINGS_TAG_SEQ = [
    "writeProtection", "view", "zoom", "removePersonalInformation", "removeDateAndTime",
    "doNotDisplayPageBoundaries", "displayBackgroundShape", "printPostScriptOverText",
    "printFractionalCharacterWidth", "printFormsData", "embedTrueTypeFonts", "embedSystemFonts",
    "saveSubsetFonts", "saveFormsData", "mirrorMargins", "alignBordersAndEdges",
    "bordersDoNotSurroundHeader", "bordersDoNotSurroundFooter", "gutterAtTop", "hideSpellingErrors",
    "hideGrammaticalErrors", "activeWritingStyle", "proofState", "formsDesign", "attachedTemplate",
    "linkStyles", "stylePaneFormatFilter", "stylePaneSortMethod", "documentType", "mailMerge",
    "revisionView", "trackRevisions", "doNotTrackMoves", "doNotTrackFormatting", "documentProtection",
    "autoFormatOverride", "styleLockTheme", "styleLockQFSet", "defaultTabStop", "autoHyphenation",
    "consecutiveHyphenLimit", "hyphenationZone", "doNotHyphenateCaps", "showEnvelope", "summaryLength",
    "clickAndTypeStyle", "defaultTableStyle", "evenAndOddHeaders", "bookFoldRevPrinting",
    "bookFoldPrinting", "bookFoldPrintingSheets", "drawingGridHorizontalSpacing",
    "drawingGridVerticalSpacing", "displayHorizontalDrawingGridEvery", "displayVerticalDrawingGridEvery",
    "doNotUseMarginsForDrawingGridOrigin", "drawingGridHorizontalOrigin", "drawingGridVerticalOrigin",
    "doNotShadeFormData", "noPunctuationKerning", "characterSpacingControl", "printTwoOnOne",
    "strictFirstAndLastChars", "noLineBreaksAfter", "noLineBreaksBefore", "savePreviewPicture",
    "doNotValidateAgainstSchema", "saveInvalidXml", "ignoreMixedContent", "alwaysShowPlaceholderText",
    "doNotDemarcateInvalidXml", "saveXmlDataOnly", "useXSLTWhenSaving", "saveThroughXslt",
    "showXMLTags", "alwaysMergeEmptyNamespace", "updateFields", "hdrShapeDefaults", "footnotePr",
    "endnotePr", "compat", "docVars", "rsids", "mathPr", "attachedSchema", "themeFontLang",
    "clrSchemeMapping", "doNotIncludeSubdocsInStats", "doNotAutoCompressPictures", "forceUpgrade",
    "captions", "readModeInkLockDown", "smartTagType", "schemaLibrary", "shapeDefaults",
    "doNotEmbedSmartTags", "decimalSymbol", "listSeparator",
]


def enable_update_fields(doc):
    """在 settings.xml 中按模式顺序插入 <w:updateFields w:val="true"/>，
    让 Word 打开时自动刷新目录等域（TOC 页码/条目随新内容更新）。"""
    settings = doc.settings.element
    for child in settings:
        if child.tag == qn("w:updateFields"):
            child.set(qn("w:val"), "true")
            return
    new = OxmlElement("w:updateFields")
    new.set(qn("w:val"), "true")
    up_idx = SETTINGS_TAG_SEQ.index("updateFields")
    for child in list(settings):
        short = child.tag.split("}")[-1] if "}" in child.tag else child.tag
        if short in SETTINGS_TAG_SEQ and SETTINGS_TAG_SEQ.index(short) > up_idx:
            child.addprevious(new)
            return
    settings.append(new)


def rebuild_toc_cache(body, gao_ids, yang_ids, gao_dirty=True, yang_dirty=True):
    """重建 TOC 域缓存中的记录条目。
    - 模板缓存已有旧记录条目 → 按旧条目样式原位替换（编号、页码、书签同步更新）；
    - 模板缓存无记录条目（被清空）→ 复制章节条目样式从零创建记录条目；
    - 页码先按「章节标题页 + 条目序号」估算，保存后由 calibrate_toc_pages 用真实渲染
      校准；该通道不可用时打开文档由 updateFields 自动刷新校正。
    gao_dirty/yang_dirty=False 时保留对应章节的旧目录条目（章节内容也未重建时）。
    返回是否成功重建。"""
    sdt = next((ch for ch in body if ch.tag == W + "sdt"), None)
    if sdt is None:
        return False
    paras = list(sdt.iter(W + "p"))
    head = None
    for p in paras:
        if head is None and any("TOC" in (t.text or "") for t in p.iter(W + "instrText")):
            head = p
            break
    if head is None:
        return False
    after = paras[paras.index(head) + 1:]
    tail = None
    for p in after:
        if not para_text(p).strip() and p.find(".//" + W + "fldChar") is not None:
            tail = p
    if tail is None:
        return False
    entries = after[:after.index(tail)]
    # 锚点：高龄/养老章节标题条目段
    anchor_gao = anchor_yang = None
    for p in entries:
        t = para_text(p)
        if anchor_gao is None and "高龄工作内容" in t:
            anchor_gao = p
        elif anchor_gao is not None and anchor_yang is None and "养老工作内容" in t:
            anchor_yang = p
    if anchor_gao is None or anchor_yang is None:
        log.warning("目录缓存中未找到 高龄/养老 章节条目，目录记录条目未重建（打开时仍会刷新）")
        return False
    # 高龄记录条目 = 高龄锚点与养老锚点之间；养老记录条目 = 养老锚点之后。
    # 注意：缓存条目把 编号+页码 合并在同一 w:t（如 "202609-016"），故用前缀匹配。
    def is_rec_entry(p):
        return re.match(r"\d{6}-\d{2}", para_text(p).strip()) is not None

    gao_rec = [p for p in entries[entries.index(anchor_gao) + 1:entries.index(anchor_yang)]
               if is_rec_entry(p)]
    yang_rec = [p for p in entries[entries.index(anchor_yang) + 1:]
                if is_rec_entry(p)]

    def page_of(p):
        m = re.search(r"(\d+)\s*$", para_text(p))
        return int(m.group(1)) if m else None

    def make_entry(tpl, rec_id, bm_name, page):
        """复制目录条目段：文本里编号换成新编号、尾部页码换成新页码，书签目标换成新锚点。
        文本中没有编号（用章节条目当模板从零创建）时，整体替换为 编号+页码。
        记录条目统一为二级目录格式（样式 5 toc 2，与 redis/nginx 同级）。"""
        e = copy.deepcopy(tpl)
        ts = list(e.iter(W + "t"))
        if ts:
            txt = "".join(x.text or "" for x in ts)
            if re.search(r"\d{6}-\d{2}", txt):
                # 编号 + 旧页码合并在同一文本（如 "202609-016"）→ 换新编号，页码用新值
                txt = rec_id + str(page)
            else:
                # 无编号（用章节条目当模板从零创建）→ 整体替换为 编号+页码
                txt = "%s%d" % (rec_id, page)
            ts[0].text = txt
            for t in ts[1:]:
                r = t.getparent()
                if r is not None:
                    r.getparent().remove(r)
        for x in e.iter(W + "instrText"):
            t = x.text or ""
            if "_Toc" in t:
                x.text = TOC_BM_RE.sub(bm_name, t)
        # 与 redis/nginx 同级的二级目录格式：样式 5（toc 2，左缩进 420）
        ensure_pstyle(e, "5")
        return e

    def replace_entries(anchor, old_list, ids_and_bm, tpl_src=None):
        """有旧条目 → 用旧条目样式；无旧条目 → 用 tpl_src（章节条目）从零创建。"""
        if old_list:
            tpl = copy.deepcopy(old_list[0])
            for p in old_list:
                p.getparent().remove(p)
        elif tpl_src is not None:
            tpl = copy.deepcopy(tpl_src)
        else:
            return False
        cur = anchor
        for rec_id, bm_name, page in ids_and_bm:
            e = make_entry(tpl, rec_id, bm_name, page)
            cur.addnext(e)
            cur = e
        return True

    # 页码估算：章节标题页 + 条目序号（约每张记录表一页）；真实页码由校准/打开刷新修正
    base_gao = page_of(anchor_gao) or 5
    base_yang = page_of(anchor_yang) or (base_gao + 1)
    gao_seq = [(rid, "_TocYuebao%03d" % i, base_gao + 1 + i) for i, rid in enumerate(gao_ids)]
    yang_seq = [(rid, "_TocYuebao%03d" % (len(gao_ids) + i), base_yang + 1 + i)
                for i, rid in enumerate(yang_ids)]
    done = []
    if gao_dirty and replace_entries(anchor_gao, gao_rec, gao_seq, tpl_src=anchor_gao):
        done.append("高龄 %d 条" % len(gao_ids))
    if yang_dirty and replace_entries(anchor_yang, yang_rec, yang_seq, tpl_src=anchor_gao):
        done.append("养老 %d 条" % len(yang_ids))
    # 目录条目统一压缩行距（样式 toc 1 段前 265 twips 偏大，条目增多后会溢出到第 2 页，
    # 正文被迫与目录同页，影响排版与页码校准）
    for p in entries:
        ppr = p.find(W + "pPr")
        if ppr is None:
            ppr = OxmlElement("w:pPr")
            p.insert(0, ppr)
        sp = ppr.find(W + "spacing")
        if sp is None:
            sp = OxmlElement("w:spacing")
            first = ppr[0] if len(ppr) else None
            if first is not None and first.tag == W + "pStyle":
                first.addnext(sp)
            else:
                ppr.insert(0, sp)
        sp.set(qn("w:before"), "0")
        sp.set(qn("w:after"), "0")
        sp.set(qn("w:line"), "240")
        sp.set(qn("w:lineRule"), "auto")
    if done:
        log.info("目录缓存已重建：%s（页码为估算值，稍后按渲染校准）", "、".join(done))
    else:
        log.warning("目录记录条目未重建（模板目录缓存中无对应旧条目）")
    return bool(done)


def find_lark_cli():
    """探测 lark-cli 转换器：优先 PATH，其次 Doubao 环境常见位置。
    找不到返回 None（目录页码校准自动降级为估算值，不影响生成）。"""
    p = shutil.which("lark-cli")
    if p:
        return p
    profile = os.path.join(os.path.expanduser("~"), "AppData", "Local", "Doubao",
                           "User Data", "Profile 1", "sandbox_envs_dir", "envs")
    if os.path.isdir(profile):
        for env in os.listdir(profile):
            cand = os.path.join(profile, env, "override_dlcs", "lark-cli.exe")
            if os.path.exists(cand):
                return cand
    return None


def calibrate_toc_pages(docx_path, log):
    """目录页码校准：用 lark-cli 把已保存文档转 PDF，PyMuPDF 定位各条目标题实际所在页，
    回写目录缓存页码（替代估算值）。lark-cli / PyMuPDF 不可用或转换失败时静默降级，
    打开文档时由 updateFields 自动刷新校正。返回是否校准成功。"""
    from lxml import etree
    import zipfile
    cli = find_lark_cli()
    if cli is None:
        log.info("目录页码校准：未找到 lark-cli，页码保持估算值（打开文档时自动刷新校正）")
        return False
    workdir = tempfile.mkdtemp(prefix="yuebao_pg_")
    tmp_path = os.path.join(workdir, "calibrated.docx")
    try:
        src = os.path.join(workdir, "input.docx")
        pdf = os.path.join(workdir, "document.pdf")
        shutil.copy2(docx_path, src)
        try:
            subprocess.run(
                [cli, "docs", "+word-to-pdf", "--file", "input.docx",
                 "--output", "document.pdf", "--if-exists", "error", "--format", "json"],
                cwd=workdir, capture_output=True, timeout=180)
        except Exception as e:
            log.warning("目录页码校准：转换命令执行失败：%s", e)
            return False
        if not os.path.exists(pdf) or os.path.getsize(pdf) == 0:
            log.warning("目录页码校准：转换未产出 PDF（lark-cli 不可用或需登录），页码保持估算值")
            return False
        import pymupdf
        pages = []
        with pymupdf.open(pdf) as pdfdoc:
            for i in range(2, pdfdoc.page_count):  # 封面页跳过，正文从第 3 页起（目录可能占 1-2 页）
                pages.append((i + 1, pdfdoc.load_page(i).get_text()))

        # 正文起始页：以「1. 系统总体运行状态」正文内容（唯一文本）定位，
        # 目录可能溢出到第 3 页，不能简单跳过前两页。
        start_pg = None
        for pageno, text in pages:
            if "系统总体负载在可承载范围" in text:
                start_pg = pageno
                break
        if start_pg is None:
            start_pg = 3

        def first_page(key, from_pg=None):
            lo = from_pg if from_pg is not None else start_pg
            for pageno, text in pages:
                if pageno >= lo and key in text:
                    return pageno
            return None

        # 章节锚点页：高龄/养老记录条目编号各自从 01 起（如 202610-01），
        # 校准须从所属章节标题页之后搜索，否则会误匹配到前一章节的同编号条目
        gao_pg = first_page("高龄工作内容")
        yang_pg = first_page("养老工作内容")

        # 写 word/document.xml 中目录缓存条目的页码到临时副本
        updated = 0
        with zipfile.ZipFile(docx_path) as zin, \
                zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "word/document.xml":
                    root = etree.fromstring(data)
                    body = root.find(W + "body")
                    sdt = next((ch for ch in body if ch.tag == W + "sdt"), None)
                    if sdt is not None:
                        cur_sec = None
                        for p in sdt.iter(W + "p"):
                            txt = para_text(p)
                            if not txt.strip():
                                continue
                            if "高龄工作内容" in txt:
                                cur_sec = "gao"
                            elif "养老工作内容" in txt:
                                cur_sec = "yang"
                            key = None
                            if re.match(r"\d{6}-\d{2}", txt.strip()):
                                key = re.match(r"\d{6}-\d{2}", txt.strip()).group(0)
                            elif "处理人签字" in txt:
                                key = "处理人签字"
                            elif "处室领导签字" in txt:
                                key = "处室领导签字"
                            else:
                                # 章节条目文本是「标题+页码」合并（如 "1. 系统总体运行状态：2"），
                                # 先删尾部页码再取标题作为匹配 key
                                base = re.sub(r"\d+$", "", txt)
                                base = re.sub(r"^\d+\.\s*", "", base).rstrip("：")
                                if base:
                                    key = re.sub(r"[。\s]+$", "", base)
                            if not key:
                                continue
                            from_pg = None
                            if cur_sec == "gao" and gao_pg is not None:
                                from_pg = gao_pg
                            elif cur_sec == "yang" and yang_pg is not None:
                                from_pg = yang_pg
                            pg = first_page(key, from_pg)
                            if pg is None:
                                continue
                            # 尾部页码可能分散在多个 run（如 "处理人签字：…签字日期：" 与 "5"），
                            # 逐个 w:t 找尾部数字替换；编号+页码合并文本优先走编号分支。
                            # 纯编号 run（如 "202610-01"）不是页码，跳过以免把编号尾部误当页码改写。
                            for t in p.iter(W + "t"):
                                s = t.text or ""
                                m = re.search(r"(\d{6}-\d{2})(\d+)\s*$", s)
                                if m:
                                    t.text = s[:m.start()] + m.group(1) + str(pg)
                                    break
                                if re.fullmatch(r"\d{6}-\d{2}", s.strip()):
                                    continue
                                m = re.search(r"(\d+)\s*$", s)
                                if m:
                                    t.text = s[:m.start()] + str(pg)
                                    break
                            else:
                                continue
                            updated += 1
                    data = etree.tostring(root, xml_declaration=True,
                                          encoding="UTF-8", standalone=True)
                zout.writestr(item, data)
        if not updated:
            log.warning("目录页码校准：未匹配到可校准的目录条目，页码保持估算值")
            return False
        # 覆盖写回（重试以避开杀软/索引/预览进程的瞬时占用）
        with open(tmp_path, "rb") as f:
            blob = f.read()
        last_err = None
        for wait in (0.5, 1.0, 2.0):
            try:
                with open(docx_path, "wb") as f:
                    f.write(blob)
                log.info("目录页码已按实际渲染校准 %d 条", updated)
                return True
            except OSError as e:
                last_err = e
                time.sleep(wait)
        log.warning("目录页码校准：写回文件被占用（%s），页码保持估算值（打开时自动刷新校正）", last_err)
        return False
    except Exception as e:
        log.warning("目录页码校准失败（保持估算值，打开时自动刷新校正）：%s", e)
        return False
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def ensure_toc_pagebreak(body, log):
    """目录 sdt 之后的正文首个非空段强制分页：
    目录可能不足一页（条目压缩后），否则正文首章会挤进目录页，
    导致目录与正文混排、页码校准的正文起始页定位失败。"""
    sdt = next((ch for ch in body if ch.tag == W + "sdt"), None)
    if sdt is None:
        return
    for pel in sdt.itersiblings():
        if pel.tag == W + "p" and para_text(pel).strip():
            ppr = pel.find(W + "pPr")
            if ppr is None:
                ppr = OxmlElement("w:pPr")
                pel.insert(0, ppr)
            if ppr.find(W + "pageBreakBefore") is None:
                pb = OxmlElement("w:pageBreakBefore")
                first = ppr[0] if len(ppr) else None
                if first is not None and first.tag in (W + "pStyle", W + "keepNext", W + "keepLines"):
                    first.addnext(pb)
                else:
                    ppr.insert(0, pb)
                log.info("目录后正文首段已设置分页（目录与正文各占一页）")
            return


def rebuild_work_section(doc, body, label, recs, src_doc, heading_tpl, spacer_tpl,
                         header_el, remove_els, bm_start, year, month):
    """重建「高龄/养老工作内容」章节：有记录 → 删除章节旧内容后插入
    记录标题段+记录表+空段；无记录 → 保留模板原内容并记日志。
    header_el / remove_els 必须来自「重建前」的 body 快照（元素引用不受后续
    插入导致索引偏移的影响；若重新 list(body) 再按旧索引切片，会误删新内容）。"""
    if not recs:
        log.warning("未找到 %04d%02d %s记录，保留模板原内容", year, month, label)
        return
    for el in remove_els:
        body.remove(el)
    tbls = [import_table(doc, src_doc, r["tbl"]) for r in recs]
    rebuild_section(body, header_el, [{"id": r["id"], "tbl": t}
                                      for r, t in zip(recs, tbls)],
                    heading_tpl, spacer_tpl, bm_start=bm_start)
    log.info("已重建「%s工作内容」章节（%d 条）", label, len(recs))


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    log = setup_logging()
    log.info("=" * 60)
    log.info("月报生成开始")
    try:
        cfg = load_config(CONFIG_FILE)
        base = cfg.get("grafana", "url").rstrip("/")
        user = cfg.get("grafana", "username")
        pwd = cfg.get("grafana", "password")
        title = cfg.get("grafana", "dashboard")
        interval = cfg.get("grafana", "interval") or "2m"
        servers = dict(cfg.items("servers"))
        out_dir = (cfg.get("output", "dir") or BASE_DIR).strip()
        m = dict(cfg.items("monthly"))

        # 配置路径去首尾空白（避免手改 ini 时带空格导致找不到文件）
        tpl_path = os.path.join(BASE_DIR, m.get("template", "").strip())
        gao_path = os.path.join(BASE_DIR, m.get("高龄记录", "").strip())
        yang_path = os.path.join(BASE_DIR, m.get("养老记录", "").strip())
        for label, p in (("月报模板", tpl_path), ("高龄运维记录", gao_path), ("养老运维记录", yang_path)):
            if not os.path.exists(p):
                log.error("错误：%s不存在: %s", label, p)
                sys.exit(2)
        os.makedirs(out_dir, exist_ok=True)

        # 1) 报告月份 / 期间 / 封面日期
        period_cfg = m.get("period", "").strip()
        if period_cfg:
            mm = PERIOD_RE.search(period_cfg)
            if mm:
                year, month = int(mm.group(1)), int(mm.group(2))
                new_period = period_cfg
                log.info("报告期间（配置）: %s", new_period)
            else:
                # 配置的期间格式不合法 → 回退到自动推导，不中断运行
                year, month = detect_report_month(gao_path, yang_path)
                new_period = "%04d-%02d-01~%04d-%02d-%02d" % (
                    year, month, year, month, calendar.monthrange(year, month)[1])
                log.warning("配置 period=%r 格式不合法，已回退自动推导: %s", period_cfg, new_period)
        else:
            year, month = detect_report_month(gao_path, yang_path)
            new_period = "%04d-%02d-01~%04d-%02d-%02d" % (
                year, month, year, month, calendar.monthrange(year, month)[1])
            log.info("报告期间（自动）: %s", new_period)
        report_date = (m.get("report_date", "").strip()
                       or datetime.datetime.now().strftime("%Y年%m月%d日"))
        log.info("封面日期: %s", report_date)

        # 2) 读取运维记录
        gao_recs = parse_records(gao_path, year, month)
        yang_recs = parse_records(yang_path, year, month)
        log.info("高龄记录 %d 条、养老记录 %d 条（报告月份 %04d-%02d）",
                 len(gao_recs), len(yang_recs), year, month)

        # 3) Grafana 指标（失败不影响出表，保留模板原值并记日志）
        metrics = {}
        if not pwd:
            log.warning("未配置 Grafana 密码，服务器主要运行指标保留模板原值")
        else:
            try:
                metrics = fetch_metrics(base, user, pwd, title, interval, servers)
            except Exception:
                log.exception("Grafana 指标采集失败，服务器主要运行指标保留模板原值")

        # 4) 生成
        doc = Document(tpl_path)
        body = doc.element.body
        old_period, old_date = find_old(body)
        pairs = []
        if old_period and old_period != new_period:
            pairs.append((old_period, new_period))
        if old_date and old_date != report_date:
            pairs.append((old_date, report_date))
        if pairs:
            replace_texts_global(body, pairs)
            log.info("日期替换: %s -> %s；%s -> %s", old_period, new_period, old_date, report_date)

        if metrics:
            fill_metrics_table(doc.tables[0], metrics)

        # 4.1) 指标表监控截图：模板已有旧图 → 原位替换为最新截图；无旧图 → 表格后新行插入
        png_path = os.path.join(BASE_DIR, "月报监控截图_%s.png"
                                % datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
        screenshot_ok = False
        if metrics and render_monitor_image(metrics, png_path):
            try:
                embed_monitor_image(doc, png_path)
                screenshot_ok = True
            except Exception:
                log.exception("监控截图嵌入失败，保留模板原图")
        else:
            log.warning("无监控数据，指标表截图未更新（保留模板原图）")

        # 定位第 7/8 节标题与签字段
        children = list(body)
        h7 = h8 = sign = None
        for i, ch in enumerate(children):
            if ch.tag != W + "p":
                continue
            t = para_text(ch)
            if h7 is None and "高龄工作内容" in t:
                h7 = i
            elif h7 is not None and h8 is None and "养老工作内容" in t:
                h8 = i
            elif h8 is not None and sign is None and "处理人签字" in t:
                sign = i
        if h7 is None or h8 is None:
            log.warning("模板中未找到 高龄/养老 工作内容章节标题，未重建记录章节")
        else:
            gao_doc = Document(gao_path)
            yang_doc = Document(yang_path)
            # 样式源：模板章节内有内容 → 取章节内首条记录标题/空段；
            # 模板章节无内容 → 全文档兜底找同类样式源（实现"无内容则插入"）；
            # 仍找不到 → 用内置规范样式（仿宋 12pt 加粗），保证记录标题格式正确
            section_els = children[h7 + 1:h8]
            heading_tpl = (section_els[0] if section_els
                           else find_record_heading(children) or make_default_heading())
            spacer_tpl = find_spacer(section_els) if section_els else find_spacer(children)
            yang_end = sign if sign is not None else len(children) - 1
            rebuild_work_section(
                doc, body, "高龄", gao_recs, gao_doc,
                heading_tpl, spacer_tpl, children[h7], children[h7 + 1:h8], 0, year, month)
            rebuild_work_section(
                doc, body, "养老", yang_recs, yang_doc,
                heading_tpl, spacer_tpl, children[h8], children[h8 + 1:yang_end],
                len(gao_recs), year, month)

            # 目录缓存按最新内容重建（页码先估算，保存后按实际渲染校准）
            rebuild_toc_cache(body, [r["id"] for r in gao_recs], [r["id"] for r in yang_recs],
                              gao_dirty=bool(gao_recs), yang_dirty=bool(yang_recs))
            # 目录与正文强制分页（目录不足一页时正文首章会挤入目录页）
            ensure_toc_pagebreak(body, log)

        # 打开时让 Word 自动刷新目录域（TOC 页码/条目会随新内容更新）
        enable_update_fields(doc)

        # 导入的记录表/截图可能复制源文档的图片、书签 id，重编号为全局唯一
        renumber_doc_ids(doc)

        out_name = m.get("输出名称", "{month}月市民政养老平台运维报告.docx").format(month=month)
        out_path = os.path.join(out_dir, out_name)
        # 保存重试：瞬态占用（杀软/索引/预览进程）时最多等 3 次
        last_err = None
        for _ in range(3):
            try:
                doc.save(out_path)
                break
            except PermissionError as e:
                last_err = e
                log.warning("输出文件被占用，1 秒后重试保存: %s", out_path)
                time.sleep(1)
        else:
            log.error("输出文件无法写入（可能正被 Word/WPS 打开）: %s", out_path)
            raise last_err
        if screenshot_ok and os.path.exists(png_path):
            os.remove(png_path)
            log.info("监控截图已嵌入月报并删除原图: %s", png_path)
        # 目录页码按实际渲染校准（转换通道不可用时自动降级，不影响产物可用性）
        calibrate_toc_pages(out_path, log)
        log.info("已生成月报: %s", out_path)
        log.info("月报生成结束（日志：%s）", LOG_FILE)
    except Exception:
        log.exception("月报生成失败")
        print("月报生成失败，详见日志：%s" % LOG_FILE)
        sys.exit(1)


if __name__ == "__main__":
    main()
