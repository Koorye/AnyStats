"""统一风格的 /api/v1 资源接口。

URL 约定：
  /api/v1/<resource>             资源列表（分页）
  /api/v1/<resource>/<id>        单个资源
  /api/v1/<resource>/<子资源>     资源下的统计/趋势/明细

所有成功响应统一为 {"code": 0, "message": "ok", "data": ...}；
分页数据统一为 data = {items, total, page, page_size}；
错误响应统一为 {"code": <HTTP 状态码>, "message": "...", "data": ...}。
"""

import csv
import io
import json
from datetime import date, datetime
from sqlite3 import Connection
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .. import crud
from ..cache import cached
from ..collectors.github import ensure_issues_cached
from ..config import SOURCE_LABELS, settings
from ..countries import COUNTRY_NAMES
from ..database import get_db
from ..response import ok
from ..scheduler import trigger_async
from ..security import require_admin

router = APIRouter(prefix="/api/v1")

DOWNLOAD_SOURCES = ("huggingface", "modelscope")
CACHE_TTL = 30.0


def _cache_key(name: str, *parts) -> tuple:
    return (name, settings.DB_PATH, *parts)


def _github_overview(conn: Connection, *, refresh_issues: bool = False) -> dict | None:
    cfg = settings.SOURCES.get("github") or {}
    if not settings.source_active("github"):
        return None
    if refresh_issues:
        ensure_issues_cached(conn, cfg)
    repo = crud.github.get_repo(conn, cfg.get("repo"))
    if not repo:
        return None
    return {
        **repo,
        "issue_count": crud.github.issue_count(
            conn, cfg.get("repo"), include_prs=bool(cfg.get("include_prs"))
        ),
    }


def _download_sources(conn: Connection) -> list[dict]:
    stats = {item["source"]: item for item in crud.downloads.source_summary(conn)}
    items = []
    for name in DOWNLOAD_SOURCES:
        cfg = settings.SOURCES.get(name) or {}
        stat = stats.get(name) or {"repos": 0, "downloads": 0, "latest_fetched_at": None}
        items.append(
            {
                "source": name,
                "label": SOURCE_LABELS.get(name, name),
                "enabled": bool(cfg.get("enabled")),
                "active": settings.source_active(name),
                "org": cfg.get("org") or "",
                "repos": stat["repos"],
                "configured_repos": len(cfg.get("repos") or []),
                "downloads": stat["downloads"],
                "latest_fetched_at": stat["latest_fetched_at"],
            }
        )
    return items


# ---------------------------------------------------------------- 统计总览

@router.get("/stats", tags=["stats"])
def stats_overview(conn: Connection = Depends(get_db)):
    """全站统计总览：登记、下载、论文、洞察、GitHub。"""
    data = cached(
        _cache_key("stats.overview"),
        CACHE_TTL,
        lambda: {
            "submissions": crud.submissions.stats_summary(conn),
            "downloads": crud.downloads.summary(conn),
            "papers": crud.papers.stats_summary(conn) if settings.source_active("paper") else None,
            "insights": crud.papers.insights_summary(conn) if settings.insights_active() else None,
            "github": _github_overview(conn),
            "sources": settings.public_info()["sources"],
            "sync": settings.sync_summary(),
        },
    )
    return ok(data)


@router.get("/stats/submissions", tags=["stats"])
def stats_submissions(conn: Connection = Depends(get_db)):
    """登记统计：主体/单位去重、国家、机构类型、版本、月度趋势。"""
    data = cached(
        _cache_key("stats.submissions"),
        CACHE_TTL,
        lambda: crud.submissions.stats_summary(conn),
    )
    return ok(data)


@router.get("/stats/downloads", tags=["stats"])
def stats_downloads(
    days: int = Query(default=30, ge=1, le=365),
    conn: Connection = Depends(get_db),
):
    """下载统计：总览 + 各渠道最新值 + 每日趋势。"""
    data = cached(
        _cache_key("stats.downloads", days),
        CACHE_TTL,
        lambda: {
            "summary": crud.downloads.summary(conn),
            "latest": crud.downloads.latest_by_source(conn),
            "trend": {"days": days, "series": crud.downloads.trend_series(conn, days=days)},
        },
    )
    return ok(data)


@router.get("/stats/papers", tags=["stats"])
def stats_papers(conn: Connection = Depends(get_db)):
    """论文统计：引用数、年份、期刊、Top 被引、快照 + 全文洞察汇总。"""
    data = cached(
        _cache_key("stats.papers"),
        CACHE_TTL,
        lambda: {
            **crud.papers.stats_summary(conn),
            "insights": crud.papers.insights_summary(conn),
        },
    )
    return ok(data)


@router.get("/stats/github", tags=["stats"])
def stats_github(conn: Connection = Depends(get_db)):
    """GitHub 统计：仓库最新指标 + issues 数 + 每日快照。"""
    data = cached(
        _cache_key("stats.github"),
        CACHE_TTL,
        lambda: {
            "repo": _github_overview(conn),
            "issues": crud.github.list_issues(
                conn,
                (settings.SOURCES.get("github") or {}).get("repo") or "",
                limit=int((settings.SOURCES.get("github") or {}).get("issue_limit") or 50),
                include_prs=bool((settings.SOURCES.get("github") or {}).get("include_prs")),
            ),
            "snapshots": crud.github.snapshots(
                conn, (settings.SOURCES.get("github") or {}).get("repo")
            ),
        },
    )
    return ok(data)


# ---------------------------------------------------------------- 登记

@router.get("/submissions/stats", tags=["submissions"])
def submissions_stats(conn: Connection = Depends(get_db)):
    """公开：登记聚合统计。"""
    return ok(crud.submissions.stats_summary(conn))


@router.get("/submissions/countries", tags=["submissions"])
def submissions_countries(conn: Connection = Depends(get_db)):
    """公开：按国家/地区去重主体与单位。"""
    items = crud.submissions.country_breakdown(conn)
    for item in items:
        item["country_name"] = COUNTRY_NAMES.get(item["country"], item["country"])
    return ok({"items": items, "total": len(items)})


@router.get("/submissions/organizations", tags=["submissions"])
def submissions_organizations(conn: Connection = Depends(get_db)):
    """公开：机构类型 -> 单位的两级分布。"""
    items = crud.submissions.org_tree(conn)
    return ok(
        {
            "items": items,
            "total": sum(len(group["organizations"]) for group in items),
        }
    )


@router.get("/submissions/export", tags=["submissions"])
def submissions_export(
    country: str | None = None,
    affiliation_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    _: None = Depends(require_admin),
    conn: Connection = Depends(get_db),
):
    """管理员：导出登记明细 CSV（UTF-8 BOM）。"""
    rows = crud.submissions.export_rows(
        conn,
        country=country,
        affiliation_type=affiliation_type,
        date_from=date_from,
        date_to=date_to,
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(crud.submissions.EXPORT_COLUMNS)
    for row in rows:
        record = dict(row)
        writer.writerow(
            ["" if record.get(column) is None else record.get(column)
             for column in crud.submissions.EXPORT_COLUMNS]
        )
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="submissions.csv"'},
    )


# ---------------------------------------------------------------- 下载

@router.get("/downloads", tags=["downloads"])
def downloads_list(
    source: str | None = Query(default=None, description="huggingface / modelscope"),
    q: str | None = Query(default=None, description="repo_id 关键字"),
    repo_id: str | None = Query(default=None, description="精确仓库 id"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    conn: Connection = Depends(get_db),
):
    """公开：按仓库获取最新下载量（过滤 / 分页 / 按下载量倒序）。"""
    data = cached(
        _cache_key("downloads.list", source, q, repo_id, page, page_size),
        CACHE_TTL,
        lambda: crud.downloads.download_info(
            conn,
            settings.SOURCES,
            source=source,
            q=q,
            repo_id=repo_id,
            page=page,
            page_size=page_size,
        ),
    )
    return ok(data)


@router.get("/downloads/sources", tags=["downloads"])
def downloads_sources(conn: Connection = Depends(get_db)):
    """公开：各下载渠道的仓库数、累计下载与最近采集时间。"""
    data = cached(
        _cache_key("downloads.sources"),
        CACHE_TTL,
        lambda: {"items": _download_sources(conn)},
    )
    return ok(data)


@router.get("/downloads/summary", tags=["downloads"])
def downloads_summary(conn: Connection = Depends(get_db)):
    """公开：全站下载总览（渠道、仓库数、下载量、更新时间）。"""
    data = cached(
        _cache_key("downloads.summary"),
        CACHE_TTL,
        lambda: crud.downloads.summary(conn),
    )
    return ok(data)


@router.get("/downloads/trend", tags=["downloads"])
def downloads_trend(
    days: int = Query(default=30, ge=1, le=365),
    conn: Connection = Depends(get_db),
):
    """公开：各渠道每日累计下载趋势。"""
    data = cached(
        _cache_key("downloads.trend", days),
        CACHE_TTL,
        lambda: {
            "days": days,
            "latest": crud.downloads.latest_by_source(conn),
            "series": crud.downloads.trend_series(conn, days=days),
        },
    )
    return ok(data)


def _timeseries_payload(conn: Connection, requested_until: str, days: int) -> dict:
    """运行时曲线：按请求截止日取 asOf，跨渠道累计 + 渠道最新值。"""
    as_of = crud.downloads.latest_date(conn, requested_until)
    current = crud.downloads.latest_date(conn)
    latest = (
        crud.downloads.latest_by_source(conn, as_of)
        if as_of and as_of != current
        else crud.downloads.latest_by_source(conn)
    ) if as_of else []
    total = sum(int(item["downloads"] or 0) for item in latest)
    points = crud.downloads.total_series(conn, days=days, until=as_of) if as_of else []
    if total:
        if points and points[-1]["date"] == as_of:
            points[-1] = {"date": as_of, "cumulative": total}
        elif not points or points[-1]["date"] != as_of:
            points.append({"date": as_of, "cumulative": total})
    return {
        "schemaVersion": 1,
        "timezone": settings.TIMEZONE,
        "requestedUntil": requested_until,
        "asOf": as_of,
        "stale": as_of is None or as_of < requested_until,
        "trends": [
            {
                "id": settings.SITE_ID,
                "name": settings.SITE_NAME,
                "total": total,
                "points": points,
                "latest": [
                    {"source": item["source"], "downloads": int(item["downloads"] or 0)}
                    for item in latest
                ],
            }
        ],
    }


@router.get("/downloads/timeseries", tags=["downloads"])
def downloads_timeseries(
    response: Response,
    until: date | None = Query(
        default=None,
        description="截止日期 YYYY-MM-DD；默认站点时区的今天",
    ),
    days: int = Query(default=90, ge=1, le=3650),
    conn: Connection = Depends(get_db),
):
    """运行时下载曲线：完整元数据 + 跨渠道累计 points + 渠道 latest。

    前端只需用 points 画图、asOf 显示数据日期、stale 显示“尚未更新”。
    """
    now = datetime.now(ZoneInfo(settings.TIMEZONE))
    requested_until = (until or now.date()).isoformat()
    payload = cached(
        _cache_key("downloads.timeseries", requested_until, days),
        CACHE_TTL,
        lambda: _timeseries_payload(conn, requested_until, days),
    )
    data = dict(payload)
    data["generatedAt"] = now.isoformat(timespec="seconds")
    response.headers["Cache-Control"] = "public, max-age=30"
    return ok(data)


@router.get("/downloads/metrics", tags=["downloads"])
def downloads_metrics(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    source: str | None = None,
    _: None = Depends(require_admin),
    conn: Connection = Depends(get_db),
):
    """管理员：下载量原始快照。"""
    rows, total = crud.downloads.list_metrics(
        conn, page=page, page_size=page_size, source=source
    )
    return ok(
        {
            "items": [dict(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }
    )


@router.get("/downloads/metrics/{metric_id}", tags=["downloads"])
def downloads_metric(
    metric_id: int,
    _: None = Depends(require_admin),
    conn: Connection = Depends(get_db),
):
    """管理员：单条下载快照。"""
    metric = crud.downloads.get_metric(conn, metric_id)
    if metric is None:
        raise HTTPException(status_code=404, detail="下载快照不存在")
    return ok(metric)


@router.get("/downloads/{source}/{repo_id:path}", tags=["downloads"])
def downloads_repo_detail(
    source: str,
    repo_id: str,
    days: int = Query(default=30, ge=1, le=365),
    conn: Connection = Depends(get_db),
):
    """公开：单个仓库的最新下载量 + 每日历史。"""
    latest = crud.downloads.get_repo_metric(conn, source, repo_id)
    if latest is None:
        raise HTTPException(status_code=404, detail="下载快照不存在")
    latest["url"] = crud.downloads.repo_url(
        source, repo_id, settings.SOURCES.get(source)
    )
    return ok(
        {
            "source": source,
            "repo_id": repo_id,
            "latest": latest,
            "history": crud.downloads.repo_history(conn, source, repo_id, days=days),
            "days": days,
        }
    )


# ---------------------------------------------------------------- 论文

@router.get("/papers", tags=["papers"])
def papers_list(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    year: int | None = None,
    q: str | None = Query(default=None, description="标题/作者/期刊关键词"),
    role: str | None = Query(default=None, description="用途角色过滤"),
    min_citations: int | None = Query(default=None, ge=0),
    country_code: str | None = Query(default=None, description="按单位国家/地区代码过滤，如 CN/HK/US"),
    has_insight: bool | None = Query(default=None, description="是否有全文分析结果"),
    conn: Connection = Depends(get_db),
):
    """公开：引用论文列表（含用途分析、单位国家代码、情感统计等完整字段）。"""
    items, total = crud.papers.list_papers(
        conn,
        page=page,
        page_size=page_size,
        year=year,
        q=q,
        role=role,
        min_citations=min_citations,
        country_code=country_code,
        has_insight=has_insight,
    )
    return ok({"items": items, "total": total, "page": page, "page_size": page_size})


@router.get("/papers/stats", tags=["papers"])
def papers_stats(conn: Connection = Depends(get_db)):
    """公开：论文引用统计与全文洞察汇总。"""
    data = crud.papers.stats_summary(conn)
    data["insights"] = crud.papers.insights_summary(conn)
    return ok(data)


@router.get("/papers/insights", tags=["papers"])
def papers_insights(conn: Connection = Depends(get_db)):
    """公开：数据用途 / 他人评价 / 关键词汇总。"""
    return ok(crud.papers.insights_summary(conn))


@router.get("/papers/snapshots", tags=["papers"])
def papers_snapshots(conn: Connection = Depends(get_db)):
    """公开：种子论文每日引用快照与种子论文元信息。"""
    return ok(crud.papers.list_snapshots(conn))


@router.get("/papers/roles", tags=["papers"])
def papers_roles(conn: Connection = Depends(get_db)):
    """公开：论文用途分类分布（训练集/基础数据/评测基准/微调等）。"""
    data = cached(
        _cache_key("papers.roles"),
        CACHE_TTL,
        lambda: crud.papers.paper_roles(conn),
    )
    return ok(data)


@router.get("/papers/countries", tags=["papers"])
def papers_countries(conn: Connection = Depends(get_db)):
    """公开：论文单位国家/地区分布（论文参与数 + 单位出现次数）。"""
    data = cached(
        _cache_key("papers.countries"),
        CACHE_TTL,
        lambda: crud.papers.paper_countries(conn),
    )
    return ok(data)


@router.get("/papers/export", tags=["papers"])
def papers_export(
    format: str = Query(default="json", pattern="^(json|csv)$"),
    year: int | None = None,
    role: str | None = None,
    min_citations: int | None = Query(default=None, ge=0),
    country_code: str | None = None,
    conn: Connection = Depends(get_db),
):
    """公开：导出全部论文（含用途分析、单位国家代码、评价/关键词）。

    CSV 适合直接给表格/BI；JSON 返回与列表项一致的完整结构。
    """
    items, total = crud.papers.list_papers(
        conn,
        page=1,
        page_size=10000,
        year=year,
        role=role,
        min_citations=min_citations,
        country_code=country_code,
    )
    if format == "json":
        return ok({"items": items, "total": total})

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "id", "s2_id", "arxiv_id", "doi", "title", "authors", "year",
        "publication_date", "venue", "citation_count", "abstract",
        "role", "role_label", "usage", "keywords", "comments",
        "sentiment_positive", "sentiment_neutral", "sentiment_negative",
        "affiliations", "country_codes", "url", "analyzed_at", "model",
        "first_seen_at", "updated_at",
    ])
    for item in items:
        sentiments = item.get("sentiment_counts") or {}
        writer.writerow([
            item.get("id"), item.get("s2_id"), item.get("arxiv_id"), item.get("doi"),
            item.get("title"), "; ".join(item.get("authors") or []), item.get("year"),
            item.get("publication_date"), item.get("venue"), item.get("citation_count"),
            item.get("abstract"), item.get("role"), item.get("role_label"),
            item.get("usage"), "; ".join(item.get("keywords") or []),
            json.dumps(item.get("comments") or [], ensure_ascii=False),
            sentiments.get("positive", 0), sentiments.get("neutral", 0),
            sentiments.get("negative", 0),
            "; ".join(
                f"{aff['name']}={aff['country_code']}"
                for aff in (item.get("affiliations") or [])
            ),
            ";".join(item.get("country_codes") or []),
            item.get("url"), item.get("analyzed_at"), item.get("model"),
            item.get("first_seen_at"), item.get("updated_at"),
        ])
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="papers.csv"'},
    )


@router.get("/papers/{paper_id}", tags=["papers"])
def paper_detail(paper_id: int, conn: Connection = Depends(get_db)):
    """公开：单篇论文详情（元数据 + 全文分析）。"""
    paper = crud.papers.get_paper(conn, paper_id)
    if paper is None:
        raise HTTPException(status_code=404, detail="论文不存在")
    return ok(paper)


# ---------------------------------------------------------------- GitHub

@router.get("/github", tags=["github"])
def github_overview(conn: Connection = Depends(get_db)):
    """公开：仓库指标 + open issues + 每日快照。"""
    cfg = settings.SOURCES.get("github") or {}
    if not settings.source_active("github"):
        return ok({"enabled": False, "repo": None, "issues": [], "snapshots": []})
    data = _github_overview(conn, refresh_issues=True) or {"repo": cfg.get("repo")}
    return ok(
        {
            "enabled": True,
            "repo": data,
            "issues": crud.github.list_issues(
                conn,
                cfg.get("repo") or "",
                limit=int(cfg.get("issue_limit") or 50),
                include_prs=bool(cfg.get("include_prs")),
            ),
            "snapshots": crud.github.snapshots(conn, cfg.get("repo")),
        }
    )


@router.get("/github/repo", tags=["github"])
def github_repo(conn: Connection = Depends(get_db)):
    """公开：GitHub 仓库最新指标。"""
    return ok(_github_overview(conn))


@router.get("/github/issues", tags=["github"])
def github_issues(
    limit: int | None = Query(default=None, ge=1, le=500),
    conn: Connection = Depends(get_db),
):
    """公开：open issues 列表。"""
    cfg = settings.SOURCES.get("github") or {}
    if settings.source_active("github"):
        ensure_issues_cached(conn, cfg)
    repo = cfg.get("repo") or ""
    include_prs = bool(cfg.get("include_prs"))
    items = crud.github.list_issues(
        conn,
        repo,
        limit=limit or int(cfg.get("issue_limit") or 50),
        include_prs=include_prs,
    )
    return ok({"repo": repo, "items": items, "total": len(items)})


@router.get("/github/snapshots", tags=["github"])
def github_snapshots(conn: Connection = Depends(get_db)):
    """公开：GitHub 每日 stars/forks/issues 快照。"""
    repo = (settings.SOURCES.get("github") or {}).get("repo")
    return ok({"repo": repo, "items": crud.github.snapshots(conn, repo)})


# ---------------------------------------------------------------- 同步状态

@router.get("/sync/status", tags=["sync"])
def sync_status(conn: Connection = Depends(get_db)):
    """公开：各数据源配置、最近采集时间与进度。"""
    downloads = {item["source"]: item for item in crud.downloads.source_summary(conn)}
    paper_count, paper_latest = conn.execute(
        "SELECT COUNT(*), MAX(date) FROM paper_snapshots"
    ).fetchone()
    github_repo = crud.github.get_repo(
        conn, (settings.SOURCES.get("github") or {}).get("repo")
    )
    figures = {}
    for name, cfg in settings.SOURCES.items():
        entry = {
            "label": SOURCE_LABELS.get(name, name),
            "active": settings.source_active(name),
        }
        if name in DOWNLOAD_SOURCES:
            stat = downloads.get(name) or {}
            entry.update(
                {
                    "repos": stat.get("repos", 0),
                    "downloads": stat.get("downloads", 0),
                    "latest_fetched_at": stat.get("latest_fetched_at"),
                }
            )
        elif name == "paper":
            entry.update(
                {
                    "arxiv_id": cfg.get("arxiv_id"),
                    "papers": paper_count,
                    "latest_snapshot": paper_latest,
                }
            )
        elif name == "github":
            entry.update(
                {
                    "repo": cfg.get("repo"),
                    "stars": github_repo["stars"] if github_repo else None,
                    "latest_fetched_at": github_repo["fetched_at"] if github_repo else None,
                }
            )
        figures[name] = entry
    return ok({"scheduler": settings.sync_summary(), "sources": figures})


@router.post("/sync", tags=["sync"])
def sync_now(_: None = Depends(require_admin)):
    """管理员：后台触发一轮采集（立即返回，不阻塞请求）。"""
    return ok({"started": trigger_async()})
