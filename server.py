#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""赤舟作文批改工作台 · 后端

流程：收作文图 + 题目(文字/图) + 姓名 + 级别 → PaddleOCR 转写 → DeepSeek 批改 → WeasyPrint 出 PDF。

用法：
    python server.py                # http://127.0.0.1:8790
    python server.py --mock         # 不调模型/OCR，用假数据验证界面与 PDF

HTTP 用标准库；模型调用用 urllib；OCR 走子进程（.venvs/paddleocr）；PDF 用 weasyprint（系统 Python 已装）。
"""

import argparse
import base64
import gc
import io
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent

# ---------------------------------------------------------------- 本地路径（OCR 环境，可 env 覆盖）
OCR_PYTHON = os.environ.get("OCR_PYTHON") or r"D:\deepseek\AI探索研究\.venvs\paddleocr\Scripts\python.exe"
OCR_SCRIPT = os.environ.get("OCR_SCRIPT") or r"D:\deepseek\AI探索研究\tools\ocr\ocr.py"
OCR_LANG = os.environ.get("OCR_LANG") or "ch"

# ---------------------------------------------------------------- 配置（key 只在这/env，不进前端）
def _load_config():
    try:
        return json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


CONFIG = _load_config()
API_KEY = os.environ.get("DEEPSEEK_KEY", "").strip() or CONFIG.get("key", "").strip()
API_MODEL = os.environ.get("DEEPSEEK_MODEL", "").strip() or CONFIG.get("model", "deepseek-chat")
API_URL = os.environ.get("DEEPSEEK_API", "").strip() or CONFIG.get("api", "https://api.deepseek.com/chat/completions")

# OCR 后端：paddle（本地 PaddleOCR）｜ark（豆包视觉/火山方舟）｜moonshot（Kimi 视觉）
OCR_PROVIDER = os.environ.get("OCR_PROVIDER") or CONFIG.get("ocr", {}).get("provider", "paddle")
OCR_KEY = os.environ.get("OCR_KEY") or CONFIG.get("ocr", {}).get("key", "")
OCR_API = os.environ.get("OCR_API") or CONFIG.get("ocr", {}).get("api", "https://ark.cn-beijing.volces.com/api/v3/chat/completions")
OCR_MODEL = os.environ.get("OCR_MODEL") or CONFIG.get("ocr", {}).get("model", "")

# Gemini（自带视觉，替代豆包 OCR + DeepSeek 批改；走 Cloudflare Worker 代理）
GEMINI_KEY = (os.environ.get("GEMINI_KEY") or os.environ.get("GEMINI_API_KEY") or CONFIG.get("gemini", {}).get("key", "")).strip()
GEMINI_BASE = (os.environ.get("GEMINI_BASE") or CONFIG.get("gemini", {}).get("base", "https://gemini-proxy.zhuge-ta.workers.dev/v1beta")).rstrip("/")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL") or CONFIG.get("gemini", {}).get("model", "gemini-4-neon")
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
# 公网部署时设置访问码，防止别人白用你的额度
ACCESS_CODE = os.environ.get("ACCESS_CODE", "").strip()

# 异步任务队列（任务号 -> {status, pdf, error, ts}），带锁，支持多人并发
JOBS = {}
JOBS_LOCK = threading.Lock()

# 任务保留时长（秒）：生成的 PDF + 图片上下文都留在内存里，过久不收会越积越多
JOB_TTL_SECONDS = max(60, int(os.environ.get("JOB_TTL_SECONDS", "600") or 600))
# 内存里最多保留多少个任务结果，超出时淘汰最旧的
MAX_JOBS = max(5, int(os.environ.get("MAX_JOBS", "30") or 30))

# 重任务并发闸：Render 免费实例只有 512MB，批改 + WeasyPrint 出 PDF 都很吃内存。
# 多人同时批改会把内存打爆触发 OOM 自动重启，所以默认一次只跑一个。
MAX_CONCURRENT_JOBS = max(1, int(os.environ.get("MAX_CONCURRENT_JOBS", "1") or 1))
JOB_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)

# 单次请求体上限，防止超大图片上传把内存打爆
MAX_BODY_BYTES = max(1, int(os.environ.get("MAX_BODY_MB", "20") or 20)) * 1024 * 1024


def _prune_jobs():
    now = time.time()
    for k in [k for k, v in JOBS.items() if now - v.get("ts", 0) > JOB_TTL_SECONDS]:
        JOBS.pop(k, None)
    while len(JOBS) > MAX_JOBS:
        oldest = min(JOBS, key=lambda k: JOBS[k].get("ts", 0))
        JOBS.pop(oldest, None)


def _job_janitor():
    """定时清理过期任务，避免没有新请求时旧 PDF/图片一直占着内存。"""
    while True:
        time.sleep(60)
        with JOBS_LOCK:
            _prune_jobs()

RUBRIC = json.loads((ROOT / "rubric.json").read_text(encoding="utf-8"))
TEMPLATE = (ROOT / "report_template.html").read_text(encoding="utf-8")
CAMBRIDGE = json.loads((ROOT / "cambridge.json").read_text(encoding="utf-8"))

# ---------------------------------------------------------------- 系统提示
SYS = (
    "你是「赤舟国际教育」的英语作文批改老师。你严格按给定的评分标准与该级难度批改，"
    "不自由发挥、不套用别的考试标准。批改落到具体句子，讲机制不讲「记住」；"
    "自然成立的多解不强行改；OCR 看不清的字标「待确认」，不瞎批。"
    "**手写稿里被划掉/涂改的字，视为学生已自行改正，不要当作拼写错误来批。**"
    "**手写转写的字距和标点空格不可靠，不要提醒「标点前不要空格」「标点后要空格」这类排版问题。**"
    "所有评语（维度评语、总评、亮点、修改建议）都用温暖、鼓励、有爱的语气：先肯定学生的努力和写得好的地方，"
    "再温和地指出问题，对事不对人，不说打击人的话，给出具体可行的改进方向。你只输出 JSON，不要任何解释。"
)

JSON_SCHEMA = '''{
  "评分": {
    "内容要点": {"分数": 4, "评语": "温暖一句话：先肯定，再温和提可提升处"},
    "语法准确": {"分数": 3, "评语": "温暖一句话：先肯定，再温和提可提升处"},
    "词汇运用": {"分数": 3, "评语": "温暖一句话：先肯定，再温和提可提升处"},
    "篇章结构": {"分数": 4, "评语": "温暖一句话：先肯定，再温和提可提升处"}
  },
  "逐句批注": [{"原句": "原文句子", "改正": "改好的句子（把修正的词/短语用 **双星号** 标出，只标关键改动）", "原因": ["分点原因1", "分点原因2"]}],
  "亮点": [{"表达": "用得好的词/句", "好在哪": "为什么好，一两句"}],
  "总评": "温暖鼓励的一段话：先肯定优点，再温和指出问题，结尾鼓励",
  "修改建议": ["具体可执行的建议"],
  "升格范文": "保留原意的改写全文；把用得好的词/短语/句式用 **双星号** 包起来（3–6 处）"
}'''

MOCK_TRANSCRIPT = (
    "My name is Tom. I like playing football with my friend. "
    "Last weekend, we go to the park and play football together. It is very happy day.\n\n"
    "I think football is the best sport. It make me strong and happy."
)
MOCK_GRADE = {
    "档次": "第四档",
    "分数": 18,
    "评分": {
        "内容要点": {"分数": 4, "评语": "要点基本齐全，介绍了爱好与一次经历"},
        "词汇与语法": {"分数": 3, "评语": "基础表达准确，个别时态可再稳（go→went、make→makes）"},
        "篇章连贯": {"分数": 4, "评语": "分段清楚、衔接自然"},
        "语言得体": {"分数": 4, "评语": "语气基本合适"},
    },
    "卷面备注": "字迹清楚",
    "逐句批注": [
        {"原句": "we go to the park", "改正": "we **went** to the park", "原因": ["上周的事用一般过去时", "go 是不规则动词"]},
        {"原句": "It make me strong", "改正": "It **makes** me strong", "原因": ["主语 it 是三单", "三单现在时动词加 -s"]},
    ],
    "亮点": [{"表达": "I like playing football with my friend", "好在哪": "用 like doing 自然表达爱好"}],
    "总评": "能清楚表达爱好和经历，要点齐全；主要问题是过去时与三单时态，属该级别高频错误。",
    "修改建议": ["练一般过去时不规则动词（go/went、make/made）", "三单现在时动词加 -s 的专项练习"],
    "升格范文": "My name is Tom. I like playing football with my friends. Last weekend, we went to the park and played football together. It was a very happy day. I think football is the best sport. It makes me strong and happy.",
}


# ---------------------------------------------------------------- 工具
def extract_json(text):
    """从模型输出里抠出第一个完整 JSON 对象。"""
    if not text:
        raise ValueError("空输出")
    s = text.strip()
    s = re.sub(r"^```(?:json)?", "", s).strip()
    s = re.sub(r"```$", "", s).strip()
    start = s.find("{")
    if start < 0:
        raise ValueError("输出里没有 JSON")
    depth, in_str, esc = 0, False, False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return json.loads(s[start:i + 1])
    raise ValueError("JSON 不完整")


def count_words(text):
    return len(re.findall(r"[A-Za-z]+(?:[’'-][A-Za-z]+)*", text or ""))


def decode_image(b64):
    if "," in b64 and b64.lstrip().startswith("data:"):
        b64 = b64.split(",", 1)[1]
    return base64.b64decode(b64.strip())


def ocr_bytes(data: bytes, lang=OCR_LANG):
    """图片字节 -> (文本, 平均置信度)。走 paddleocr venv 子进程。"""
    fd, tmp = tempfile.mkstemp(suffix=".png")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        proc = subprocess.run(
            [OCR_PYTHON, OCR_SCRIPT, tmp, "--json", "--lang", lang],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"OCR 退出码 {proc.returncode}：{proc.stderr[-300:]}")
        payload = extract_json(proc.stdout)
        pages = payload.get("pages") or []
        text = "\n\n".join((p.get("text") or "").strip() for p in pages).strip()
        scores = [l.get("score", 0.0) for p in pages for l in (p.get("lines") or [])]
        conf = (sum(scores) / len(scores)) if scores else 0.0
        return text, conf
    finally:
        try:
            os.unlink(tmp)
        except Exception:
            pass


def handwriting_score(conf):
    """用 OCR 置信度粗估书写卷面（1–5），并标注需人工核对。"""
    if conf >= 0.93:
        score, word = 5, "工整美观"
    elif conf >= 0.88:
        score, word = 4, "工整"
    elif conf >= 0.80:
        score, word = 3, "基本可读"
    elif conf >= 0.70:
        score, word = 2, "潦草"
    else:
        score, word = 1, "难辨"
    note = f"{word}（OCR 置信度 {conf:.0%}，建议人工核对原图）"
    return score, note


# ---------------------------------------------------------------- 模型调用
def call_chat(api, key, payload):
    """通用 OpenAI 兼容 chat 调用，返回 message content 字符串。"""
    if not key:
        raise RuntimeError("未配置 key")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        api, data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:400]
        raise RuntimeError(f"HTTP {e.code}：{detail}")
    except Exception as e:
        raise RuntimeError(f"请求失败：{e}")
    try:
        return data["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError(f"返回格式异常：{str(data)[:300]}")


def call_gemini(parts, json_mode=False, max_tokens=32000, system=None):
    """Gemini generateContent（经 Cloudflare Worker 代理）。返回文本。"""
    if not GEMINI_KEY:
        raise RuntimeError("未配置 Gemini key：设环境变量 GEMINI_KEY，或 config.json 的 gemini.key")
    body = {"contents": [{"parts": parts}]}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    gc = {"maxOutputTokens": max_tokens, "thinkingConfig": {"thinkingBudget": 0}}
    if json_mode:
        gc["responseMimeType"] = "application/json"
    body["generationConfig"] = gc
    req = urllib.request.Request(
        f"{GEMINI_BASE}/models/{GEMINI_MODEL}:generateContent",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": BROWSER_UA, "x-goog-api-key": GEMINI_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:400]
        raise RuntimeError(f"Gemini HTTP {e.code}：{detail}")
    except Exception as e:
        raise RuntimeError(f"Gemini 请求失败：{e}")
    cands = data.get("candidates") or []
    if not cands:
        raise RuntimeError(f"Gemini 无返回：{str(data)[:300]}")
    parts_out = cands[0].get("content", {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts_out)


def _img_parts(imgs):
    """data URI 列表 → Gemini inline_data parts。"""
    import re as _re
    parts = []
    for d in (imgs or []):
        m = _re.match(r"data:([^;]+);base64,(.+)", d or "", _re.S)
        if m:
            parts.append({"inline_data": {"mime_type": m.group(1), "data": m.group(2)}})
    return parts


def call_model(prompt, imgs=None):
    """用 Gemini 批改（system + user + 可选图片 → JSON）。"""
    parts = [{"text": prompt}] + _img_parts(imgs)
    return call_gemini(parts, json_mode=True, system=SYS)


def _downscale_image(data: bytes, max_side=1000, quality=85):
    """把图片缩到 max_side 以内（JPEG）。大图更容易触发远端断连/404；失败就原样返回。"""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(data)).convert("RGB")
        img.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return data, "image/png"


def ocr_vision(data: bytes):
    """视觉模型转写手写作文 + 评估书写卷面。返回 (text, hw_score, hw_note)。带缩图与重试。"""
    if not GEMINI_KEY:
        raise RuntimeError("未配置 Gemini key：设环境变量 GEMINI_KEY，或 config.json 的 gemini.key")
    img_bytes, mime = _downscale_image(data)
    img_b64 = base64.b64encode(img_bytes).decode()
    prompt = (
        "这是学生的手写英语作文。请做两件事，只输出 JSON，不要解释：\n"
        "1. 逐句转写成英文原文，保留学生原样（含语法/拼写错误），不要修改、不要批改；看不清的字用[?]标注。\n"
        "   · **被横线划掉（crossed out / strikethrough）、涂黑、或用箭头替换掉的字，都不算数——只转写学生最终保留的那个词，被划掉的词绝不能出现在转写里。**\n"
        "     例：学生写「study has̶ is a wise idea」（has 上有一条横线划掉），必须只转写「study is a wise idea」，不要保留 has。\n"
        "     例：学生写「I am̶ want to go」，am 被划掉，只转写「I want to go」。\n"
        "   · 手写字距不可靠：标点符号**紧跟前面的单词**，不要因为字间有小空隙就加空格；逗号/句号后正常一个空格即可。\n"
        "2. 评估书写卷面：1-5 分（5=工整美观，4=工整，3=基本可读，2=潦草，1=难辨），给一句评语。\n"
        '输出 JSON：{"text":"转写全文","handwriting":{"score":1到5的整数,"note":"一句评语"}}'
    )
    parts = [
        {"text": prompt},
        {"inline_data": {"mime_type": mime, "data": img_b64}},
    ]
    last = None
    for attempt in range(3):
        try:
            raw = call_gemini(parts, json_mode=True, max_tokens=32000)
            j = extract_json(raw)
            text = (j.get("text") or "").strip()
            hw = j.get("handwriting") or {}
            try:
                hw_score = max(1, min(5, int(hw.get("score", 3))))
            except (TypeError, ValueError):
                hw_score = 3
            hw_note = str(hw.get("note", "")).strip() or "由视觉模型评估"
            return text, hw_score, hw_note
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"视觉模型调用失败（已重试 4 次）：{last}")


def transcribe(data: bytes):
    """按 OCR_PROVIDER 分派转写，统一返回 (text, hw_score, hw_note)。"""
    if OCR_PROVIDER == "paddle":
        text, conf = ocr_bytes(data)
        hw_score, hw_note = handwriting_score(conf)
        return text, hw_score, hw_note
    return ocr_vision(data)


def grade(essay_imgs, question_text, level, name="", mock=False):
    lv = RUBRIC["levels"][level]
    syskey = lv.get("system", "gaokao")
    sysd = RUBRIC["systems"][syskey]
    elements = sysd["elements"]
    if mock:
        m = dict(MOCK_GRADE)
        m["评分"] = {e: {"分数": 4, "评语": "示例评语（mock）"} for e in elements}
        return m
    elem_desc = sysd["element_desc"]
    bands = RUBRIC["bands"]

    band_lines = "\n".join(f"- {b['name']}（{b['min']}–{b['max']}分）：{b['desc']}" for b in bands)
    elem_lines = "\n".join(f"- {e}：{elem_desc[e]}" for e in elements)
    elem_sample = ",\n".join(f'    "{e}": {{"分数": 4, "评语": "对应档次的描述，一两句，温暖"}}' for e in elements)
    sample = (
        '{\n'
        '  "原文": "逐句转写全文。被划掉/涂改的字不要写进去（学生已自行改掉）；标点紧跟前面单词",\n'
        '  "卷面": {"分数": 1到5的整数, "评语": "字迹是否清楚，一句评语，不计入分数"},\n'
        '  "评分": {\n' + elem_sample + '\n  },\n'
        '  "逐句批注": [{"原句": "原文句子", "改正": "改好的句子（把修正的词/短语用 **双星号** 标出）", "原因": ["分点原因1", "分点原因2"]}],\n'
        '  "亮点": [{"表达": "用得好的词/句", "好在哪": "为什么好，一两句"}],\n'
        '  "总评": "温暖鼓励的一段话",\n'
        '  "修改建议": ["具体可执行的建议"],\n'
        '  "升格范文": "该级别优秀范文：大胆重写句式/结构，用 **双星号** 标出 3–6 处升级，分 2–3 段"\n}'
    )

    prompt = f"""你是英语作文批改老师，严格按学生级别对应的「{sysd['name']}书面表达」评分标准批改。

学生级别：{level}（{lv['target']}）
学生姓名：{name or '（未填写）'}（以此为准；不要从作文正文、落款或邮件署名里提取或替换姓名）
建议字数：{lv['words'][0]}–{lv['words'][1]} 词
该级语法范围：{lv['grammar']}
该级内容要求：{lv['content']}
该级结构要求：{lv['structure']}

【作文题目】{question_text.strip() if question_text else '（未提供题目）'}

【学生作文图片】下面是学生手写作文的照片（共 {len(essay_imgs)} 张），请**直接看图**批改，不要假设图片之外的内容。

【评分标准】按{sysd['name']}书面表达标准，{len(elements)} 个要素各 1–5 分（满分 {len(elements) * 5} 分），总分 = 各项之和。
评分要素：
{elem_lines}

批改要求：
1. 先把学生写的原文**准确转写**到 JSON 的「原文」字段：被划掉/涂改的字不要写进去（学生已自行改掉）；标点紧跟前面单词。
2. 每个要素给一个 1–5 分的分数（5=优秀）和一句温暖评语；总分由系统自动加总，你不用算。
3. 按各部分**实际水平**给分、**拉开差距**：写得好的（内容充实、有细节）给 5 分；明显薄弱的（语法/拼写错误多、影响理解）给 3 分或更低；中等给 4 分。**各要素不要给同一个分数**——例如内容好但语法差，就给「内容要点 5、词汇与语法 3」，其余按实际给 4。**内容写得好的（叙事完整、细节具体、紧扣题目）直接给 5 分，不要被语言问题连累。**
4. 逐句批改：只挑有错或可提升的句子；只要文中确有语法/用词/拼写错误，至少列 2 条；原句照抄原文；改正给正确写法，并把修正的词/短语用 **双星号** 标出（只标关键改动，不要整句标）；原因**分点写**，每点一句话，讲清机制。**被划掉/涂改的字不算错误；不要提醒「标点前不要空格」这类排版问题。**
5. 自然成立的多解不强行改。
6. 升格范文 = 一篇**该级别的优秀范文**：只在内容/思路上沿用学生的（叙事线、观点、例子），语言上**大胆重写到优秀水平**——① 重写所有平淡/生硬/啰嗦的句子，用更地道的句式（从句、分词、倒装、平行结构、更精准的动词/搭配）；② 调整段落让逻辑更清晰（分 2–3 段，段内加连接词）；③ 用 **双星号** 标出 3–6 处最亮的升级。**不要只改错——要让人一眼看出「这是升级后的版本」。** 示例：
My name is Tom. I like **playing football** with my friends.

Last weekend, we **went to the park** and played together. It was **a very happy day**.
7. 「亮点」每条都要说明「好在哪」。
8. 所有评语用温暖鼓励的语气：先肯定，再温和指出问题，给出具体可行的改进方向。
9. 「卷面」字段：字迹是否清楚（1-5 分 + 一句评语），**不计入分数**。

输出 JSON（只输出 JSON，不要解释、不要代码块）：
{sample}"""
    raw = call_model(prompt, essay_imgs)
    result = extract_json(raw)
    if not (result.get("逐句批注") or []):
        try:
            orig = result.get("原文") or ""
            fix_prompt = (
                "请只针对下面这篇学生作文，列出至少 2 条「逐句批注」，"
                '输出 JSON：{"逐句批注":[{"原句":"...","改正":"改好的句子（把修正的词用 **双星号** 标出）","原因":["分点1","分点2"]}]}\n'
                f"级别：{level}\n作文原文：\n{orig}"
            )
            fix = extract_json(call_model(fix_prompt))
            if fix.get("逐句批注"):
                result["逐句批注"] = fix["逐句批注"]
        except Exception:
            pass
    return result


# ---------------------------------------------------------------- 报告
def _bold(text):
    """转义后把 **...** 转成加粗。"""
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escape(str(text)))


def _reasons_html(v):
    """原因：列表或分号/换行分隔的字符串，渲染成分点列表。"""
    if isinstance(v, list):
        parts = [str(x) for x in v if str(x).strip()]
    else:
        parts = [p.strip() for p in re.split(r"[；;\n]", str(v)) if p.strip()]
    if not parts:
        return ""
    if len(parts) == 1:
        return escape(parts[0])
    return '<ul class="reasons">' + "".join(f"<li>{escape(p)}</li>" for p in parts) + "</ul>"


def _band_name(total, max_score):
    """中高考档位：按总分占比落到五档。"""
    p = (total / max_score) if max_score else 0
    if p >= 0.85:
        return "五档"
    if p >= 0.70:
        return "四档"
    if p >= 0.55:
        return "三档"
    if p >= 0.40:
        return "二档"
    return "一档"


def render_report(grade_json, level, name, question_text, transcript, hw_score, hw_note, essay_imgs=None, question_imgs=None):
    lv = RUBRIC["levels"][level]
    syskey = lv.get("system", "gaokao")
    sysd = RUBRIC["systems"][syskey]
    elements = sysd["elements"]
    date = datetime.now().strftime("%Y-%m-%d")
    wc = count_words(transcript)

    # 总分 = 各项之和
    elem_scores = grade_json.get("评分") or grade_json.get("要素评语") or {}
    rows = []
    total = 0
    for e in elements:
        item = elem_scores.get(e) or {}
        if isinstance(item, dict):
            sc = item.get("分数", 0)
            c = item.get("评语", "")
        else:
            sc = 0
            c = item
        sc = max(1, min(5, int(round(sc)))) if isinstance(sc, (int, float)) and sc else 0
        total += sc
        rows.append(f'<tr><td>{e}</td><td class="right">{sc}</td><td>{escape(str(c))}</td></tr>')
    max_score = len(elements) * 5
    band_name = _band_name(total, max_score)
    rows.append(f'<tr class="total-row"><td>总分</td><td class="right">{total}</td><td>{band_name}</td></tr>')
    score_th = '<th style="width:90px">要素</th><th style="width:50px">得分</th><th>评语</th>'

    # 卷面：仅备注，不计分
    hw_score = max(1, min(5, hw_score or 3))
    hw_text = (hw_note or "").strip() or "字迹基本可读"
    hw_note_html = f'<div class="note"><span class="label">卷面</span>（视觉模型 {hw_score}/5，不计入分数）{escape(hw_text)}</div>'

    ann_html = ""
    ann_list = grade_json.get("逐句批注") or grade_json.get("逐句批改") or []
    for a in ann_list:
        ann_html += (
            f'<tr><td>{escape(str(a.get("原句", "")))}</td>'
            f'<td>{_bold(a.get("改正", ""))}</td>'
            f'<td>{_reasons_html(a.get("原因", ""))}</td></tr>'
        )
    if not ann_html:
        ann_html = '<tr><td colspan="3">（无批注）</td></tr>'

    hl = grade_json.get("亮点") or []
    if hl:
        items = []
        for x in hl:
            if isinstance(x, dict):
                e = escape(str(x.get("表达", x.get("亮点", ""))))
                w = escape(str(x.get("好在哪", x.get("为什么", ""))))
                items.append(f"<li><strong>{e}</strong>：{w}</li>")
            else:
                items.append(f"<li>{escape(str(x))}</li>")
        hl_html = '<ul class="suggest">' + "".join(items) + "</ul>"
    else:
        hl_html = '<div class="note">（无明显亮点）</div>'
    sug = grade_json.get("修改建议") or []
    sug_html = '<ol class="suggest">' + "".join(f"<li>{escape(str(x))}</li>" for x in sug) + "</ol>" if sug else '<div class="note">（无）</div>'

    if question_imgs:
        q_inner = "".join(f'<img src="{u}" alt="题目截图">' for u in question_imgs)
        q_block = f'<h2 class="sec">〇、作文题</h2><div class="essay-img">{q_inner}<div class="cap">题目截图</div></div>'
    else:
        q = (question_text or "").strip()
        q_block = f'<h2 class="sec">〇、作文题</h2><div class="note">{escape(q) if q else "（未提供题目）"}</div>'

    polished_html = _bold(str(grade_json.get("升格范文", "")) or "（无）").replace("\n", "<br>")

    if essay_imgs:
        e_inner = "".join(f'<img src="{u}" alt="作文原稿">' for u in essay_imgs)
        essay_html = f'{e_inner}<div class="cap">学生手写原稿</div>'
    else:
        essay_html = '<div class="note">（无作文图）</div>'

    html = TEMPLATE
    fill = {
        "{{NAME}}": escape(name or "学生"),
        "{{LEVEL}}": escape(level),
        "{{TARGET}}": escape(lv["target"]),
        "{{WORDS}}": str(wc),
        "{{DATE}}": date,
        "{{TOTAL}}": str(total),
        "{{MAX}}": str(max_score),
        "{{SCORE_HEADER}}": f"{len(elements)} 项 × 5 分（满分 {max_score}）",
        "{{SCORE_TH}}": score_th,
        "{{HW_NOTE}}": hw_note_html,
        "{{BAND}}": band_name,
        "{{QUESTION_BLOCK}}": q_block,
        "{{ESSAY_IMG}}": essay_html,
        "{{SCORE_TABLE}}": "".join(rows),
        "{{ANNOTATIONS}}": ann_html,
        "{{HIGHLIGHTS}}": hl_html,
        "{{OVERALL}}": escape(str(grade_json.get("总评", "")) or "（无）"),
        "{{SUGGESTIONS}}": sug_html,
        "{{POLISHED}}": polished_html,
    }
    for token, val in fill.items():
        html = html.replace(token, val)
    return html


def html_to_pdf(html):
    from weasyprint import HTML  # 懒加载，系统 Python 已装
    return HTML(string=html).write_pdf()


def rerender_pdf(ctx, grade_json):
    """用（可能被助教改过的）grade_json 按原上下文重新渲染 PDF。"""
    if ctx.get("kind") == "cambridge":
        html = render_cambridge_report(grade_json, ctx["exam"], ctx["part"], ctx["name"], ctx["question_text"], ctx["transcript"], ctx["essay_imgs"], ctx["question_imgs"])
    else:
        html = render_report(grade_json, ctx["level"], ctx["name"], ctx["question_text"], ctx["transcript"], ctx["hw_score"], ctx["hw_note"], ctx["essay_imgs"], ctx["question_imgs"])
    return html_to_pdf(html)


# ---------------------------------------------------------------- 请求处理
def handle_grade(req):
    name = (req.get("name") or "").strip()
    if not name:
        raise ValueError("请填写学生姓名")
    level = (req.get("level") or "").strip()
    if level not in RUBRIC["levels"]:
        raise ValueError("请选择有效的学生级别")

    mock = bool(req.get("mock")) or SERVER_MOCK

    # 作文图：支持多张（essay_images 列表）或单张（essay_image），向后兼容
    # 取完立即从 req 移除原始 base64，避免批改/出 PDF 期间还占着一份大图
    essay_b64s = [b for b in (req.pop("essay_images", None) or []) if isinstance(b, str) and b.strip()]
    if not essay_b64s:
        single = (req.pop("essay_image", None) or "").strip()
        essay_b64s = [single] if single else []
    if not essay_b64s:
        raise ValueError("缺少作文图片")

    # 作文图缩到适合 PDF + 传给 Gemini 的尺寸（不再单独 OCR，直接交给批改）
    essay_imgs = []
    while essay_b64s:
        d = decode_image(essay_b64s.pop(0))
        img_bytes, img_mime = _downscale_image(d, max_side=1000)
        essay_imgs.append(f"data:{img_mime};base64,{base64.b64encode(img_bytes).decode()}")
        del d

    # 题目：文字 + 多张截图。截图用于显示（直接用图）；OCR 出的文字只用于批改参考
    question_text = (req.get("question_text") or "").strip()
    q_b64s = [b for b in (req.pop("question_images", None) or []) if isinstance(b, str) and b.strip()]
    if not q_b64s:
        single_q = (req.pop("question_image", None) or "").strip()
        q_b64s = [single_q] if single_q else []
    if not question_text and not q_b64s:
        raise ValueError("请填写作文题目（文字或截图），否则无法判断内容是否偏题")
    question_imgs = []
    q_texts = []
    while q_b64s:
        q_data = decode_image(q_b64s.pop(0))
        if not mock:
            qt, _, _ = transcribe(q_data)
            if qt:
                q_texts.append(qt)
        q_bytes, q_mime = _downscale_image(q_data)
        question_imgs.append(f"data:{q_mime};base64,{base64.b64encode(q_bytes).decode()}")
        del q_data
    question_for_grading = question_text
    if q_texts:
        extra = "\n".join(q_texts)
        question_for_grading = (question_text + "\n" + extra).strip() if question_text else extra

    if mock:
        grade_json = grade([], question_for_grading, level, name, True)
        transcript = MOCK_TRANSCRIPT
        hw_score, hw_note = 4, "mock 模式示例"
    else:
        grade_json = grade(essay_imgs, question_for_grading, level, name, False)
        transcript = (grade_json.get("原文") or "").strip()
        hw = grade_json.get("卷面") or {}
        try:
            hw_score = max(1, min(5, int(hw.get("分数", 3))))
        except (TypeError, ValueError):
            hw_score = 3
        hw_note = str(hw.get("评语") or "").strip() or "由视觉模型评估"

    html = render_report(grade_json, level, name, question_text, transcript, hw_score, hw_note, essay_imgs, question_imgs)
    ctx = {"kind": "zhongkao", "level": level, "name": name, "question_text": question_text,
           "transcript": transcript, "hw_score": hw_score, "hw_note": hw_note,
           "essay_imgs": essay_imgs, "question_imgs": question_imgs}
    return html_to_pdf(html), grade_json, ctx


# ---------------------------------------------------------------- 剑桥专项（KET / PET / FCE）
def _cam_band(total, max_score):
    p = (total / max_score) if max_score else 0
    if p >= 0.85:
        return "优秀 (Excellent)"
    if p >= 0.70:
        return "良好 (Good)"
    if p >= 0.55:
        return "合格 (Pass)"
    return "待提升 (Below Pass)"


MOCK_CAM_GRADE = {
    "评分": {
        "Content": {"分数": 4, "评语": "要点基本齐全，能看出你想表达的意思。"},
        "Communicative Achievement": {"分数": 3, "评语": "语气大体合适，可再贴近文体要求。"},
        "Organisation": {"分数": 4, "评语": "分段清楚，衔接自然。"},
        "Language": {"分数": 3, "评语": "基础表达准确，个别时态可再稳。"},
    },
    "逐句批注": [
        {"原句": "we go to the park", "改正": "we **went** to the park", "原因": ["上周的事用一般过去时", "go 是不规则动词"]},
        {"原句": "It make me strong", "改正": "It **makes** me strong", "原因": ["主语 it 是三单", "三单现在时动词加 -s"]},
    ],
    "亮点": [{"表达": "I like playing football with my friend", "好在哪": "用 like doing 自然表达爱好"}],
    "总评": "完成度不错，能清楚表达爱好与一次经历；再稳一稳时态会更棒。",
    "修改建议": ["练一般过去时不规则动词", "三单现在时加 -s"],
    "升格范文": "My name is Tom. I like playing football with my friends. Last weekend, we went to the park and played football together. It was a very happy day.",
}


def grade_cambridge(essay_imgs, question_text, exam_code, part_code, mock=False):
    if mock:
        return MOCK_CAM_GRADE
    exam = next((e for e in CAMBRIDGE["exams"] if e["code"] == exam_code), None)
    if not exam:
        raise ValueError("未知考试")
    part = next((p for p in exam["parts"] if p["code"] == part_code), None)
    if not part:
        raise ValueError("未知题型")
    crit = part["criteria"]
    crit_lines = [f"- {c}（{CAMBRIDGE['criteria'][c]['zh']}）：{CAMBRIDGE['criteria'][c]['desc']}" for c in crit]
    crit_text = "\n".join(crit_lines)
    sample_crit = ",\n".join(
        f'    "{c}": {{"分数": 4, "评语": "温暖一句话：先肯定，再温和提可提升处"}}' for c in crit
    )
    sample = (
        '{\n'
        '  "原文": "逐句转写全文。被划掉/涂改的字不要写进去（学生已自行改掉）；标点紧跟前面单词",\n'
        '  "卷面": {"分数": 1到5的整数, "评语": "字迹是否清楚，一句评语，不计入分数"},\n'
        '  "评分": {\n' + sample_crit + '\n  },\n'
        '  "逐句批注": [{"原句": "原文句子", "改正": "改好的句子（把修正的词/短语用 **双星号** 标出）", "原因": ["分点原因1", "分点原因2"]}],\n'
        '  "亮点": [{"表达": "用得好的词/句", "好在哪": "为什么好，一两句"}],\n'
        '  "总评": "温暖鼓励的一段话：先肯定优点，再温和指出问题，结尾鼓励",\n'
        '  "修改建议": ["具体可执行的建议"],\n'
        '  "升格范文": "该级别优秀范文：大胆重写句式/结构，用 **双星号** 标出 3–6 处升级，分 2–3 段"\n}'
    )
    prompt = f"""你按剑桥英语考试 {exam['name']}（{exam['cefr']}）的写作评分标准批改。

考试：{exam['name']}（{exam['cefr']}）
题型：{part['label']}
题型要求：{part.get('task', '')}
最低字数：{part['words']}
高分目标字数：{part.get('words_high', part['words'])}（达到此字数说明内容展开更充分，是拿高分的重要信号）
本题满分：{part['max']} 分

【作文题目】{question_text.strip() if question_text else '（未提供题目）'}

【学生作文图片】下面是学生手写作文的照片（共 {len(essay_imgs)} 张），请**直接看图**批改，不要假设图片之外的内容。

【评分标准】{len(crit)} 项，每项 0–5 分：
{crit_text}
（0=未作答/完全不可理解；3=达到该级别基本要求；5=优秀，目标读者完全理解/欣赏）

批改要求：
1. 先把学生写的原文**准确转写**到 JSON 的「原文」字段：被划掉/涂改的字不要写进去（学生已自行改掉）；标点紧跟前面单词。
2. 严格按 {exam['name']} 的评分标准与题型要求判定，不要套用中高考或其它考试的标准。按各项**实际水平**给分、**拉开差距**：写出彩的项给 5 分；明显薄弱的项（语法/拼写错误多、影响理解）给 3 分或更低；中等给 4 分。**各评分项不要给同一个分数**——例如内容好但语法差，就给「Content 5、Language 3」，其余按实际给 4。**Content 写得好的（叙事完整、细节具体、紧扣题目）直接给 5 分，不要被语言问题连累。**
3. 逐句批改：只挑有错或可提升的句子；只要确有语法/用词/拼写错误，至少列 2 条；原句照抄；改正给正确写法，把修正的词用 **双星号** 标出（只标关键改动）；原因分点写，讲机制。**被划掉/涂改的字不算错误；不要提醒「标点前不要空格」这类排版问题。**
4. 自然成立的多解不强行改。
5. 升格范文 = 一篇**该级别的优秀范文**：只在内容/思路上沿用学生的（叙事线、观点、例子），语言上**大胆重写到优秀水平**——① 重写所有平淡/生硬/啰嗦的句子，用更地道的句式（从句、分词、倒装、平行结构、更精准的动词/搭配）；② 调整段落让逻辑更清晰（分 2–3 段，段内加连接词）；③ 用 **双星号** 标出 3–6 处最亮的升级。**不要只改错——要让人一眼看出「这是升级后的版本」。** 示例：
My name is Tom. I like **playing football** with my friends.

Last weekend, we **went to the park** and played together. It was **a very happy day**.
6. 亮点每条都要说明「好在哪」。
7. 所有评语用温暖鼓励的语气，先肯定再建议。
8. 字数：明显低于最低字数（{part['words']}）时，在 Content 评语里温和指出「篇幅偏短、要点展开不足」；接近或达到高分目标字数（{part.get('words_high', part['words'])}）时，肯定其内容展开充分。
9. 「卷面」字段：字迹是否清楚（1-5 分 + 一句评语），**不计入分数**。

输出 JSON（只输出 JSON，不要解释、不要代码块）：
{sample}"""
    raw = call_model(prompt, essay_imgs)
    return extract_json(raw)


def render_cambridge_report(grade_json, exam_code, part_code, name, question_text, transcript, essay_imgs, question_imgs):
    exam = next(e for e in CAMBRIDGE["exams"] if e["code"] == exam_code)
    part = next(p for p in exam["parts"] if p["code"] == part_code)
    crit = part["criteria"]
    date = datetime.now().strftime("%Y-%m-%d")
    wc = count_words(transcript)

    scores = grade_json.get("评分") or {}
    rows = []
    total = 0
    for c in crit:
        item = scores.get(c) or {}
        sc = item.get("分数", 0)
        sc = 3 if not isinstance(sc, (int, float)) else int(round(sc))
        sc = max(0, min(5, sc))
        total += sc
        rows.append(f'<tr><td>{c}（{CAMBRIDGE["criteria"][c]["zh"]}）</td><td class="right">{sc}</td><td>{escape(str(item.get("评语", "")))}</td></tr>')
    total = max(0, min(part["max"], total))
    band = _cam_band(total, part["max"])
    rows.append(f'<tr class="total-row"><td>总分</td><td class="right">{total}</td><td>{band}</td></tr>')

    ann_html = ""
    ann_list = grade_json.get("逐句批注") or grade_json.get("逐句批改") or []
    for a in ann_list:
        ann_html += (
            f'<tr><td>{escape(str(a.get("原句", "")))}</td>'
            f'<td>{_bold(a.get("改正", ""))}</td>'
            f'<td>{_reasons_html(a.get("原因", ""))}</td></tr>'
        )
    if not ann_html:
        ann_html = '<tr><td colspan="3">（无批注）</td></tr>'

    hl = grade_json.get("亮点") or []
    if hl:
        items = []
        for x in hl:
            if isinstance(x, dict):
                e = escape(str(x.get("表达", x.get("亮点", ""))))
                w = escape(str(x.get("好在哪", x.get("为什么", ""))))
                items.append(f"<li><strong>{e}</strong>：{w}</li>")
            else:
                items.append(f"<li>{escape(str(x))}</li>")
        hl_html = '<ul class="suggest">' + "".join(items) + "</ul>"
    else:
        hl_html = '<div class="note">（无明显亮点）</div>'
    sug = grade_json.get("修改建议") or []
    sug_html = '<ol class="suggest">' + "".join(f"<li>{escape(str(x))}</li>" for x in sug) + "</ol>" if sug else '<div class="note">（无）</div>'

    if question_imgs:
        q_inner = "".join(f'<img src="{u}" alt="题目截图">' for u in question_imgs)
        q_block = f'<h2 class="sec">〇、作文题</h2><div class="essay-img">{q_inner}<div class="cap">题目截图</div></div>'
    else:
        q = (question_text or "").strip()
        q_block = f'<h2 class="sec">〇、作文题</h2><div class="note">{escape(q) if q else "（未提供题目）"}</div>'

    polished_html = _bold(str(grade_json.get("升格范文", "")) or "（无）").replace("\n", "<br>")

    if essay_imgs:
        e_inner = "".join(f'<img src="{u}" alt="作文原稿">' for u in essay_imgs)
        essay_html = f'{e_inner}<div class="cap">学生手写原稿</div>'
    else:
        essay_html = '<div class="note">（无作文图）</div>'

    html = TEMPLATE
    fill = {
        "{{NAME}}": escape(name or "学生"),
        "{{LEVEL}}": escape(f"{exam['name']} · {part['label']}"),
        "{{TARGET}}": escape(f"{part['words']} · {part.get('words_high','')}"),
        "{{WORDS}}": str(wc),
        "{{DATE}}": date,
        "{{TOTAL}}": str(total),
        "{{MAX}}": str(part["max"]),
        "{{SCORE_HEADER}}": f"{len(crit)} 项 × 5 分 = {part['max']} 分",
        "{{SCORE_TH}}": '<th style="width:90px">维度</th><th style="width:50px">得分</th><th>评语</th>',
        "{{HW_NOTE}}": "",
        "{{BAND}}": band,
        "{{QUESTION_BLOCK}}": q_block,
        "{{ESSAY_IMG}}": essay_html,
        "{{SCORE_TABLE}}": "".join(rows),
        "{{ANNOTATIONS}}": ann_html,
        "{{HIGHLIGHTS}}": hl_html,
        "{{OVERALL}}": escape(str(grade_json.get("总评", "")) or "（无）"),
        "{{SUGGESTIONS}}": sug_html,
        "{{POLISHED}}": polished_html,
    }
    for token, val in fill.items():
        html = html.replace(token, val)
    return html


def handle_grade_cam(req):
    name = (req.get("name") or "").strip()
    if not name:
        raise ValueError("请填写学生姓名")
    exam_code = (req.get("exam") or "").strip()
    part_code = (req.get("part") or "").strip()
    exam = next((e for e in CAMBRIDGE["exams"] if e["code"] == exam_code), None)
    if not exam:
        raise ValueError("请选择考试（KET/PET/FCE）")
    part = next((p for p in exam["parts"] if p["code"] == part_code), None)
    if not part:
        raise ValueError("请选择写作题型")

    mock = bool(req.get("mock")) or SERVER_MOCK

    # 取完立即从 req 移除原始 base64，避免批改/出 PDF 期间还占着一份大图
    essay_b64s = [b for b in (req.pop("essay_images", None) or []) if isinstance(b, str) and b.strip()]
    if not essay_b64s:
        single = (req.pop("essay_image", None) or "").strip()
        essay_b64s = [single] if single else []
    if not essay_b64s:
        raise ValueError("缺少作文图片")

    # 作文图缩到适合 PDF + 传给 Gemini 的尺寸（不再单独 OCR）
    essay_imgs = []
    while essay_b64s:
        d = decode_image(essay_b64s.pop(0))
        img_bytes, img_mime = _downscale_image(d, max_side=1000)
        essay_imgs.append(f"data:{img_mime};base64,{base64.b64encode(img_bytes).decode()}")
        del d

    question_text = (req.get("question_text") or "").strip()
    q_b64s = [b for b in (req.pop("question_images", None) or []) if isinstance(b, str) and b.strip()]
    if not q_b64s:
        single_q = (req.pop("question_image", None) or "").strip()
        q_b64s = [single_q] if single_q else []
    if not question_text and not q_b64s:
        raise ValueError("请填写作文题目（文字或截图），否则无法判断内容是否偏题")
    question_imgs = []
    q_texts = []
    while q_b64s:
        q_data = decode_image(q_b64s.pop(0))
        if not mock:
            qt, _, _ = transcribe(q_data)
            if qt:
                q_texts.append(qt)
        q_bytes, q_mime = _downscale_image(q_data)
        question_imgs.append(f"data:{q_mime};base64,{base64.b64encode(q_bytes).decode()}")
        del q_data
    question_for_grading = question_text
    if q_texts:
        extra = "\n".join(q_texts)
        question_for_grading = (question_text + "\n" + extra).strip() if question_text else extra

    if mock:
        grade_json = grade_cambridge([], question_for_grading, exam_code, part_code, True)
        transcript = MOCK_TRANSCRIPT
    else:
        grade_json = grade_cambridge(essay_imgs, question_for_grading, exam_code, part_code, False)
        transcript = (grade_json.get("原文") or "").strip()

    html = render_cambridge_report(grade_json, exam_code, part_code, name, question_text, transcript, essay_imgs, question_imgs)
    ctx = {"kind": "cambridge", "exam": exam_code, "part": part_code, "name": name,
           "question_text": question_text, "transcript": transcript,
           "essay_imgs": essay_imgs, "question_imgs": question_imgs}
    return html_to_pdf(html), grade_json, ctx


class Handler(BaseHTTPRequestHandler):
    server_version = "EssayGrader"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/api/ping":
            def reachable(url, key):
                try:
                    headers = {"Authorization": f"Bearer {key}"} if key else {}
                    r = urllib.request.Request(url, headers=headers)
                    with urllib.request.urlopen(r, timeout=8) as resp:
                        return resp.status
                except Exception as e:
                    return f"{type(e).__name__}: {str(e)[:70]}"
            self._send(200, {
                "ocr_provider": OCR_PROVIDER,
                "ocr_model": OCR_MODEL,
                "ark": reachable(OCR_API.replace("/chat/completions", "/models"), OCR_KEY),
                "deepseek": reachable("https://api.deepseek.com/models", API_KEY),
            })
            return
        if p == "/api/ping2":
            import time as _t
            tiny = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
            result = {}
            t0 = _t.time()
            try:
                payload = {"model": OCR_MODEL, "messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + tiny}},
                    {"type": "text", "text": "reply hi"}]}], "max_tokens": 10, "thinking": {"type": "disabled"}}
                raw = call_chat(OCR_API, OCR_KEY, payload)
                result.update(vision_ok=True, elapsed=round(_t.time() - t0, 1), reply=(raw or "")[:30])
            except Exception as e:
                result.update(vision_ok=False, elapsed=round(_t.time() - t0, 1), error=f"{type(e).__name__}: {str(e)[:90]}")
            self._send(200, result)
            return
        if p == "/api/result":
            if not self._auth():
                self._send(401, {"error": "需要访问码"})
                return
            jid = ""
            if "?" in self.path:
                for kv in self.path.split("?", 1)[1].split("&"):
                    if kv.startswith("job_id="):
                        jid = kv.split("=", 1)[1]
            with JOBS_LOCK:
                _prune_jobs()
                job = JOBS.get(jid)
            if not job:
                self._send(404, {"error": "任务不存在或已过期"})
                return
            st = job.get("status")
            if st == "processing":
                self._send(200, {"status": "processing"})
                return
            if st == "error":
                self._send(200, {"status": "error", "error": job.get("error", "")})
                return
            pdf = job.get("pdf") or b""
            self._send(200, pdf, "application/pdf")
            return
        if p == "/api/edit_data":
            if not self._auth():
                self._send(401, {"error": "需要访问码"})
                return
            jid = ""
            if "?" in self.path:
                for kv in self.path.split("?", 1)[1].split("&"):
                    if kv.startswith("job_id="):
                        jid = kv.split("=", 1)[1]
            with JOBS_LOCK:
                _prune_jobs()
                job = JOBS.get(jid)
            if not job or job.get("status") != "done":
                self._send(404, {"error": "任务不存在或已过期"})
                return
            self._send(200, {"grade_json": job.get("grade_json") or {}, "kind": (job.get("ctx") or {}).get("kind")})
            return
        name = "index.html" if p in ("/", "/index.html") else p.lstrip("/")
        f = (ROOT / name).resolve()
        if not str(f).startswith(str(ROOT.resolve())) or not f.is_file():
            self._send(404, {"error": "not found"})
            return
        ctype = "text/html; charset=utf-8" if f.suffix == ".html" else "application/json; charset=utf-8"
        self._send(200, f.read_bytes(), ctype)

    def _auth(self):
        if not ACCESS_CODE:
            return True
        code = self.headers.get("X-Access-Code") or ""
        if not code and "?" in self.path:
            for kv in self.path.split("?", 1)[1].split("&"):
                if kv.startswith("code="):
                    code = kv[5:]
        return code == ACCESS_CODE

    def _diag(self, req, step="all"):
        import time as _t
        out = {"step": step}
        try:
            if step == "pdf":
                t = _t.time()
                pdf = html_to_pdf("<html><body><p>你好 Hello 测试</p></body></html>")
                out.update(pdf=round(_t.time() - t, 1), pdf_bytes=len(pdf), ok=True)
                return out
            data = decode_image((req.get("essay_image") or "").strip())
            text, hw, note = "", 3, ""
            if step in ("all", "ocr"):
                t = _t.time(); text, hw, note = transcribe(data); out["ocr"] = round(_t.time() - t, 1); out["ocr_len"] = len(text)
                if step == "ocr":
                    out["ok"] = True; return out
            gj = None
            if step in ("all", "grade"):
                if step == "grade":
                    text = (req.get("essay_text") or "").strip() or "test essay text"
                t = _t.time(); gj = grade(text or "x", req.get("question_text") or "", req.get("level") or "中L1"); out["grade"] = round(_t.time() - t, 1)
                if step == "grade":
                    out["ok"] = True; return out
            t = _t.time(); html = render_report(gj, req.get("level") or "中L1", "diag", "", text or "", hw, note, ""); out["render"] = round(_t.time() - t, 1)
            t = _t.time(); pdf = html_to_pdf(html); out["pdf"] = round(_t.time() - t, 1); out["pdf_bytes"] = len(pdf)
            out["ok"] = True
        except Exception as e:
            out["ok"] = False; out["error"] = f"{type(e).__name__}: {str(e)[:120]}"
        return out

    def do_POST(self):
        path = self.path.split("?")[0]
        if path not in ("/api/grade", "/api/grade_cam", "/api/rerender", "/api/diag"):
            self._send(404, {"error": "not found"})
            return
        if not self._auth():
            self._send(401, {"error": "需要访问码"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            self._send(400, {"error": "无效的请求长度"})
            return
        if n <= 0:
            self._send(400, {"error": "请求体为空"})
            return
        if n > MAX_BODY_BYTES:
            self.close_connection = True
            self._send(413, {"error": "上传内容过大（上限 %d MB），请压缩图片后重试" % (MAX_BODY_BYTES // (1024 * 1024))})
            return
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception as e:
            self._send(400, {"error": f"bad json: {e}"})
            return
        if path == "/api/diag":
            step = "all"
            if "step=" in self.path:
                step = self.path.split("step=", 1)[1].split("&")[0]
            with JOB_SLOTS:
                try:
                    self._send(200, self._diag(req, step))
                finally:
                    gc.collect()
            return
        if path == "/api/grade":
            # 同步校验：姓名、级别必填
            if not (req.get("name") or "").strip():
                self._send(400, {"error": "请填写学生姓名"})
                return
            if (req.get("level") or "").strip() not in RUBRIC["levels"]:
                self._send(400, {"error": "请选择有效的学生级别"})
                return
            if not (req.get("question_text") or "").strip() and not [b for b in (req.get("question_images") or []) if isinstance(b, str) and b.strip()]:
                self._send(400, {"error": "请填写作文题目（文字或截图），否则无法判断内容是否偏题"})
                return
            job_id = uuid.uuid4().hex[:12]
            with JOBS_LOCK:
                _prune_jobs()
                JOBS[job_id] = {"status": "processing", "ts": time.time()}

            def _run():
                with JOB_SLOTS:
                    try:
                        pdf, gj, ctx = handle_grade(req)
                        with JOBS_LOCK:
                            JOBS[job_id] = {"status": "done", "pdf": pdf, "grade_json": gj, "ctx": ctx, "ts": time.time()}
                    except Exception as e:
                        with JOBS_LOCK:
                            JOBS[job_id] = {"status": "error", "error": f"{type(e).__name__}: {e}", "ts": time.time()}
                    finally:
                        gc.collect()

            threading.Thread(target=_run, daemon=True).start()
            self._send(202, {"job_id": job_id, "status": "processing"})
            return

        if path == "/api/grade_cam":
            # 同步校验：姓名需填、考试/题型有效
            if not (req.get("name") or "").strip():
                self._send(400, {"error": "请填写学生姓名"})
                return
            exam_code = (req.get("exam") or "").strip()
            part_code = (req.get("part") or "").strip()
            exam = next((e for e in CAMBRIDGE["exams"] if e["code"] == exam_code), None)
            if not exam:
                self._send(400, {"error": "请选择考试（KET/PET/FCE）"})
                return
            if not any(p["code"] == part_code for p in exam["parts"]):
                self._send(400, {"error": "请选择写作题型"})
                return
            if not (req.get("question_text") or "").strip() and not [b for b in (req.get("question_images") or []) if isinstance(b, str) and b.strip()]:
                self._send(400, {"error": "请填写作文题目（文字或截图），否则无法判断内容是否偏题"})
                return
            job_id = uuid.uuid4().hex[:12]
            with JOBS_LOCK:
                _prune_jobs()
                JOBS[job_id] = {"status": "processing", "ts": time.time()}

            def _run_cam():
                with JOB_SLOTS:
                    try:
                        pdf, gj, ctx = handle_grade_cam(req)
                        with JOBS_LOCK:
                            JOBS[job_id] = {"status": "done", "pdf": pdf, "grade_json": gj, "ctx": ctx, "ts": time.time()}
                    except Exception as e:
                        with JOBS_LOCK:
                            JOBS[job_id] = {"status": "error", "error": f"{type(e).__name__}: {e}", "ts": time.time()}
                    finally:
                        gc.collect()

            threading.Thread(target=_run_cam, daemon=True).start()
            self._send(202, {"job_id": job_id, "status": "processing"})
            return

        if path == "/api/rerender":
            if not self._auth():
                self._send(401, {"error": "需要访问码"})
                return
            jid = (req.get("job_id") or "").strip()
            gj = req.get("grade_json")
            with JOBS_LOCK:
                _prune_jobs()
                job = JOBS.get(jid)
            if not job or job.get("status") != "done" or not job.get("ctx"):
                self._send(404, {"error": "任务不存在或已过期"})
                return
            try:
                with JOB_SLOTS:
                    pdf = rerender_pdf(job["ctx"], gj if isinstance(gj, dict) else job.get("grade_json"))
            except Exception as e:
                self._send(500, {"error": f"{type(e).__name__}: {e}"})
                return
            finally:
                gc.collect()
            self._send(200, pdf, "application/pdf")
            return


SERVER_MOCK = False

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8790")))
    _default_host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    ap.add_argument("--host", default=os.environ.get("HOST", _default_host))
    ap.add_argument("--mock", action="store_true", help="不调模型/OCR，用假数据验证界面与 PDF")
    a = ap.parse_args()
    SERVER_MOCK = a.mock
    print(f"赤舟作文批改工作台 → http://{a.host}:{a.port}")
    print(f"模型 {API_MODEL} ｜ {'MOCK 模式' if a.mock else '真实调用'} ｜ OCR 后端 {OCR_PROVIDER}")
    print(f"API key {'已配置' if API_KEY else '未配置（填 config.json 的 key 或设 DEEPSEEK_KEY）'}")
    print("Ctrl+C 停止")
    threading.Thread(target=_job_janitor, daemon=True).start()
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()
