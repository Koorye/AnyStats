"""论文单位与国家代码自动分析。

数据流：
  1. 优先使用 paper_insights 已缓存的 MinerU markdown；
  2. 否则抓取 arXiv HTML 首页；
  3. 大模型抽取「作者单位」列表；
  4. 大模型给每个单位一个 ISO 3166-1 alpha-2 国家/地区代码（CN/HK/US...）；
  5. 没有大模型或调用失败时，用本地关键词规则兜底；
  6. 写入 paper_affiliations（每个单位独立一行）。

新论文由 collectors/registry.py 在论文引用采集后自动调用；已有记录会跳过。
"""

import json
import logging
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

import httpx

from ..config import ROOT, settings
from ..countries import COUNTRY_NAMES
from ..crud import papers as crud_papers

log = logging.getLogger("anystats.affiliations")

MAX_TEXT = 20000
MAX_UNITS = 20


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- 本地兜底规则

HK_HINTS = ("hong kong", "hkust", "cuhk", "city university of hong kong",
            "hong kong polytechnic", "hong kong embodied")
MO_HINTS = ("macau", "macao")
TW_HINTS = ("taiwan",)

FOREIGN_HINTS = {
    "SG": ("singapore", "nanyang technological", "s-lab"),
    "US": ("united states", "stanford", "carnegie mellon", "massachusetts institute",
           "university of california", "uc berkeley", "uc san diego", "nvidia",
           "meta ai", "university of southern california", "vanderbilt",
           "arizona state", "harvard", "princeton", "cornell", "columbia",
           "university of washington", "georgia tech", "purdue", "ucla"),
    "CA": ("canada", "mcgill", "university of british columbia", "ubc",
           "university of toronto", "waterloo"),
    "GB": ("united kingdom", "university of oxford", "oxford", "imperial college",
           "university of nottingham", "cambridge", "university college london"),
    "DE": ("germany", "technical university of munich", "max planck"),
    "FR": ("france", "inria", "kyutai", "cnrs", "école", "ecole", "enpc",
           "ligm", "ip paris"),
    "CH": ("switzerland", "eth zurich"),
    "KR": ("korea", "seoul national", "kaist", "korea advanced", "samsung",
           "rlwrld"),
    "JP": ("japan", "university of tokyo", "kyoto university"),
    "AE": ("united arab emirates", "mohamed bin zayed"),
    "SA": ("saudi arabia", "king abdullah"),
    "RU": ("russia", "sber"),
    "AU": ("australia", "australian national", "monash", "university of sydney"),
    "IL": ("israel", "technion", "hebrew university"),
    "NL": ("netherlands", "delft university", "tu delft"),
}

CN_HINTS = (
    "china", "chinese", "beijing", "shanghai", "shenzhen", "guangzhou", "hangzhou",
    "nanjing", "wuhan", "xi'an", "xian", "chengdu", "tianjin", "chongqing",
    "suzhou", "hefei", "changsha", "jinan", "qingdao", "dalian", "harbin",
    "jilin", "shenyang", "xiamen", "ningbo", "wuxi", "kunming", "zhengzhou",
    "tsinghua", "peking", "fudan", "zhejiang", "jiao tong", "tongji", "beihang",
    "renmin", "nankai", "sun yat-sen", "harbin institute", "chinese academy",
    "baai", "shanghai ai lab", "shanghai artificial intelligence",
    "shanghai innovation", "hupan", "peng cheng", "qizhi", "zhongguancun",
    "westlake", "ucas", "cas", "casia", "pumc", "nudt",
)
CN_COMPANIES = (
    "alibaba", "damo", "qwen", "amap", "ant group", "ant digital", "robbyant",
    "bytedance", "tencent", "baidu", "jd.com", "jd group", "joy future",
    "jd explore", "jd cloud", "jd future", "meituan", "xiaomi", "li auto",
    "xpeng", "sensetime", "galbot", "x square", "d-robotics", "agibot",
    "robotera", "infinigence", "striding", "sharpa", "linkerbot", "lumos",
    "xspark", "ropedia", "genrobot", "maniformer", "kraxis", "archebase",
    "huazhi", "magine", "lightwheel", "boden", "damon", "gentelli", "gigaai",
    "io-ai", "cocomatrix", "rimbot", "ola dimensions", "primebot", "noematrix",
    "aether ai", "infiforce", "yinwang", "spatialtemporal", "futian",
    "starvla", "beingbeyond", "dreamx", "uniwam", "ace robotics", "tars",
    "gamma robotics", "anyverse", "teleai", "china telecom", "intellifusion",
    "simplexity", "synapath", "synapx", "ai2 robotics", "freinexus",
    "evolving machines", "mondo robotics",
)

EXACT = {
    "the university of texas at dallas": "US",
    "stanford university": "US",
    "nvidia": "US",
    "university of california, san diego": "US",
    "massachusetts institute of technology": "US",
    "the university of hong kong": "HK",
    "fudan university": "CN",
    "shanghai innovation institute": "CN",
    "logos intelligence lab": "CN",
    "sensetime research": "CN",
    "renmin university of china": "CN",
    "beijing innovation center of humanoid robotics": "CN",
    "beihang university": "CN",
    "china university of mining & technology, beijing": "CN",
    "westlake university": "CN",
    "university of electronic science and technology of china": "CN",
    "school of computer science and engineering, northeastern university": "CN",
    "institute of ai (teleai), china telecom": "CN",
    "institute of artificial intelligence, china telecom": "CN",
    "intellifusion": "CN",
    "hkust (gz)": "CN",
    "the hong kong university of science and technology (guangzhou)": "CN",
    "ai2 robotics": "CN",
    "simplexity robotics": "CN",
    "synapath": "CN",
    "synapx": "CN",
    "tars": "CN",
    "tars robotics": "CN",
    "mondo robotics": "CN",
    "evolving machines lab": "CN",
    "freinexus": "CN",
    "inco ai": "US",
}


def _clean(name: str) -> str:
    name = re.sub(r"\s+", " ", name or "").strip(" ,.;")
    for suffix in ("(Guangzhou", "(SRCB", "(GZ", "(BAAI"):
        if name.endswith(suffix):
            name += ")"
    return name


def classify_heuristic(name: str) -> str:
    text = _clean(name).lower()
    if not text:
        return "ZZ"
    if text in EXACT:
        return EXACT[text]
    if "hong kong" in text:
        return "CN" if ("guangzhou" in text or "(gz" in text) else "HK"
    if any(word in text for word in MO_HINTS):
        return "MO"
    if any(word in text for word in TW_HINTS):
        return "TW"
    for code, words in FOREIGN_HINTS.items():
        if any(word in text for word in words):
            return code
    if any(word in text for word in CN_COMPANIES):
        return "CN"
    if any(word in text for word in CN_HINTS):
        return "CN"
    return "ZZ"


# ---------------------------------------------------------------- 文本读取

class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _html_to_text(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html)
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)
    text = "".join(parser.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def _read_markdown(conn, paper: dict, cfg: dict) -> str | None:
    row = conn.execute(
        "SELECT md_path FROM paper_insights WHERE s2_id = ?", (paper["s2_id"],)
    ).fetchone()
    candidates = []
    if row and row["md_path"]:
        candidates.append(Path(row["md_path"]) if Path(row["md_path"]).is_absolute()
                          else ROOT / row["md_path"])
    cache_dir = Path(cfg.get("cache_dir") or "data/mineru")
    if not cache_dir.is_absolute():
        cache_dir = ROOT / cache_dir
    if paper.get("arxiv_id"):
        candidates.append(cache_dir / f"{paper['arxiv_id']}.md")
    for path in candidates:
        try:
            if path.exists() and path.stat().st_size > 500:
                return path.read_text(encoding="utf-8", errors="ignore")[:MAX_TEXT]
        except Exception:
            continue
    return None


def _fetch_arxiv_html(client: httpx.Client, arxiv_id: str) -> str | None:
    for url in (f"https://arxiv.org/html/{arxiv_id}",
                f"https://arxiv.org/html/{arxiv_id}v1"):
        try:
            resp = client.get(url, timeout=30, follow_redirects=True,
                              headers={"User-Agent": "AnyStats/1.0"})
            if resp.status_code == 200 and len(resp.text) > 1000:
                text = _html_to_text(resp.text)
                if text:
                    return text[:MAX_TEXT]
        except Exception as exc:
            log.debug("arXiv HTML 抓取失败 %s: %s", url, exc)
    return None


# ---------------------------------------------------------------- 大模型

def _chat_json(client: httpx.Client, llm_cfg: dict, prompt: str,
               max_tokens: int = 4000):
    key = llm_cfg.get("llm_api_key")
    if not key:
        return None
    base = (llm_cfg.get("llm_base") or "https://api.deepseek.com").rstrip("/")
    resp = client.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": llm_cfg.get("llm_model") or "deepseek-v4-flash",
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": max_tokens,
        },
        timeout=120,
    )
    content = resp.json()["choices"][0]["message"].get("content") or ""
    match = re.search(r"\{[\s\S]*\}|\[[\s\S]*\]", content)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except Exception:
        return None


def _extract_ai(client, llm_cfg, title: str, text: str) -> list[str]:
    prompt = (
        "你是论文首页信息抽取助手。请从下面文本中提取作者单位（大学、研究院、公司、实验室），"
        "每个单位一条，去掉院系/街道地址/邮箱，不要提取作者、项目页链接、基金号。"
        "只输出 JSON：{\"affiliations\": [\"单位1\", \"单位2\"]}。"
        "如果文本里没有明确单位，输出 {\"affiliations\": []}，不要猜测。\n\n"
        f"标题：{title}\n\n文本：\n{text[:14000]}"
    )
    out = _chat_json(client, llm_cfg, prompt, max_tokens=4000)
    if not isinstance(out, dict):
        return []
    items = out.get("affiliations") or []
    result = []
    for item in items:
        if isinstance(item, str) and 2 <= len(item.strip()) <= 200:
            result.append(_clean(item))
    return list(dict.fromkeys(result))[:MAX_UNITS]


def _classify_ai(client, llm_cfg, affiliations: list[str]) -> dict[str, str]:
    if not affiliations:
        return {}
    prompt = (
        "为下列论文单位标注国家/地区代码，使用 ISO 3166-1 alpha-2："
        "中国大陆 CN、香港 HK、澳门 MO、台湾 TW、美国 US、英国 GB、德国 DE、"
        "法国 FR、加拿大 CA、澳大利亚 AU、新加坡 SG、韩国 KR、日本 JP、"
        "阿联酋 AE、沙特 SA、瑞士 CH、俄罗斯 RU。无法确定就写 ZZ，不要猜。"
        "只输出 JSON：{\"items\":[{\"affiliation\":\"单位名\",\"country_code\":\"CN\"}]}。"
        "必须保留输入单位名原样。\n\n"
        + json.dumps(affiliations, ensure_ascii=False)
    )
    out = _chat_json(client, llm_cfg, prompt, max_tokens=4000)
    if not isinstance(out, dict):
        return {}
    result = {}
    for item in out.get("items") or []:
        if not isinstance(item, dict):
            continue
        name = _clean(str(item.get("affiliation") or ""))
        code = str(item.get("country_code") or "").upper()
        if name in affiliations and code in COUNTRY_NAMES:
            result[name] = code
    return result


def _extract_heuristic(text: str) -> list[str]:
    pattern = re.compile(
        r"([A-Z][A-Za-z&.\-]*(?:\s+[A-Z][A-Za-z&.\-]*){0,7}\s+"
        r"(?:University|Institute|Laboratory|Lab|Academy|College|Inc\.?|Corp\.?|"
        r"Research Center|Research))"
    )
    result = []
    for match in pattern.finditer(text):
        name = _clean(match.group(1))
        if 5 <= len(name) <= 160:
            result.append(name)
    return list(dict.fromkeys(result))[:MAX_UNITS]


# ---------------------------------------------------------------- 入口

def collect(conn, cfg: dict | None = None, *, limit: int | None = None) -> int:
    cfg = cfg or (settings.SOURCES.get("paper") or {}).get("affiliations") or {}
    if not cfg.get("enabled", True):
        return 0
    cap = limit if limit is not None else int(cfg.get("max_papers_per_run") or 10)
    rows = crud_papers.papers_missing_affiliations(conn, limit=cap)
    if not rows:
        log.info("论文单位分析：没有待处理论文")
        return 0

    llm_cfg = (settings.SOURCES.get("paper") or {}).get("insights") or {}
    use_ai = bool(cfg.get("use_ai", True) and llm_cfg.get("llm_api_key"))
    done = 0
    with httpx.Client(timeout=60, follow_redirects=True) as client:
        for paper in rows:
            text = _read_markdown(conn, paper, cfg)
            if not text:
                text = _fetch_arxiv_html(client, paper["arxiv_id"])
            if not text:
                log.warning("无全文文本，跳过单位分析：%s", paper["title"][:50])
                continue

            affiliations = []
            if use_ai:
                try:
                    affiliations = _extract_ai(client, llm_cfg, paper["title"], text)
                except Exception as exc:
                    log.warning("大模型抽取单位失败 %s: %s", paper["arxiv_id"], exc)
            if not affiliations:
                affiliations = _extract_heuristic(text)
            if not affiliations:
                log.warning("未抽取到单位，跳过：%s", paper["title"][:50])
                continue

            codes = {}
            if use_ai:
                try:
                    codes = _classify_ai(client, llm_cfg, affiliations)
                except Exception as exc:
                    log.warning("大模型国家分类失败 %s: %s", paper["arxiv_id"], exc)
            items = []
            for affiliation in affiliations:
                code = codes.get(affiliation) or classify_heuristic(affiliation)
                items.append({
                    "name": affiliation,
                    "country_code": code,
                    "method": "llm" if affiliation in codes else "heuristic",
                })
            crud_papers.replace_affiliations(conn, paper["s2_id"], items)
            done += 1
            log.info("✓ 单位分析 %s | %s 个单位 | %s",
                     paper["arxiv_id"], len(items),
                     ", ".join(f"{x['name']}={x['country_code']}" for x in items[:3]))
    log.info("论文单位分析完成：%s/%s 篇", done, len(rows))
    return done
