from app import config
from app.collectors import paper_affiliations
from app.crud import downloads, github, papers
from app.database import connect

from .test_api import ADMIN, post


def _seed_downloads():
    conn = connect()
    downloads.insert_snapshot(
        conn, "huggingface",
        [("org/pick_apple", 100, 2, None), ("org/open_door", 50, 1, None)],
    )
    downloads.insert_snapshot(conn, "modelscope", [("org/pick_apple", 30, 0, None)])


def test_downloads_api_and_dashboard(client):
    _seed_downloads()
    stats = client.get("/api/v1/stats/downloads").json()["data"]
    assert {item["source"]: item["downloads"] for item in stats["latest"]} == {
        "huggingface": 150, "modelscope": 30,
    }
    series = stats["trend"]["series"]
    assert series["huggingface"][-1]["downloads"] == 150
    assert series["modelscope"][-1]["downloads"] == 30

    sources = client.get("/api/v1/download-sources").json()["data"]["items"]
    assert {item["repo_id"] for item in sources} == {"org/pick_apple", "org/open_door"}

    dash = client.get("/api/v1/dashboard").json()["data"]
    assert dash["overview"]["downloads_latest"] == stats["latest"]
    top = {item["name"]: item for item in dash["downloads"]["top_datasets"]}
    assert top["pick_apple"]["total"] == 130  # 跨平台合并
    assert top["pick_apple"]["platforms"] == {"huggingface": 100, "modelscope": 30}
    assert top["open_door"]["total"] == 50
    assert dash["features"]["huggingface"]["has_data"] is True


def test_download_info_api(client):
    _seed_downloads()
    data = client.get("/api/v1/downloads/info?page_size=10").json()["data"]
    assert data["total"] == 3
    assert data["total_downloads"] == 180
    assert [item["repo_id"] for item in data["items"]] == [
        "org/pick_apple", "org/open_door", "org/pick_apple",
    ]
    assert data["items"][0]["source"] == "huggingface"
    assert data["items"][0]["likes"] == 2
    assert data["items"][0]["url"].startswith("https://huggingface.co/datasets/")
    totals = {item["source"]: item for item in data["source_totals"]}
    assert totals["huggingface"]["repos"] == 2
    assert totals["huggingface"]["downloads"] == 150
    assert totals["modelscope"]["downloads"] == 30

    filtered = client.get("/api/v1/downloads/info?source=modelscope").json()["data"]
    assert filtered["total"] == 1
    assert filtered["total_downloads"] == 30
    assert filtered["items"][0]["source"] == "modelscope"

    exact = client.get(
        "/api/v1/downloads/info?source=huggingface&repo_id=org/pick_apple"
    ).json()["data"]
    assert exact["total"] == 1 and exact["items"][0]["downloads"] == 100

    keyword = client.get("/api/v1/downloads/info?q=OPEN").json()["data"]
    assert keyword["total"] == 1
    assert keyword["items"][0]["repo_id"] == "org/open_door"

    page2 = client.get("/api/v1/downloads/info?page=2&page_size=1").json()["data"]
    assert page2["total"] == 3
    assert page2["items"][0]["repo_id"] == "org/open_door"


def test_unified_downloads_endpoints(client):
    _seed_downloads()

    stats = client.get("/api/v1/stats/downloads").json()["data"]
    assert stats["summary"]["downloads"] == 180
    assert stats["summary"]["repos"] == 3
    assert {item["source"]: item["downloads"] for item in stats["latest"]} == {
        "huggingface": 150, "modelscope": 30,
    }

    summary = client.get("/api/v1/downloads/summary").json()["data"]
    assert summary["downloads"] == 180
    assert summary["repos"] == 3

    sources = client.get("/api/v1/downloads/sources").json()["data"]["items"]
    by_source = {item["source"]: item for item in sources}
    assert by_source["huggingface"]["repos"] == 2
    assert by_source["huggingface"]["downloads"] == 150
    assert by_source["modelscope"]["downloads"] == 30

    listing = client.get("/api/v1/downloads?page_size=10").json()["data"]
    assert listing["total"] == 3
    assert listing["total_downloads"] == 180
    assert [item["repo_id"] for item in listing["items"]] == [
        "org/pick_apple", "org/open_door", "org/pick_apple",
    ]

    detail = client.get("/api/v1/downloads/huggingface/org/pick_apple").json()["data"]
    assert detail["latest"]["downloads"] == 100
    assert detail["latest"]["url"].startswith("https://huggingface.co/datasets/")
    assert detail["history"]

    conn = connect()
    metric_id = conn.execute(
        "SELECT id FROM download_metrics WHERE source = 'huggingface' "
        "AND repo_id = 'org/pick_apple' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert client.get(f"/api/v1/downloads/metrics/{metric_id}").status_code == 401
    metric = client.get(
        f"/api/v1/downloads/metrics/{metric_id}", headers=ADMIN
    ).json()["data"]
    assert metric["downloads"] == 100

    missing = client.get("/api/v1/downloads/huggingface/org/not-found")
    assert missing.status_code == 404
    body = missing.json()
    assert body["code"] == 404 and body["message"] and body["data"] is None


def test_unified_papers_endpoints(client, monkeypatch):
    monkeypatch.setitem(config.settings.SOURCES["paper"], "enabled", True)
    monkeypatch.setitem(config.settings.SOURCES["paper"], "arxiv_id", "2511.17441")
    conn = connect()
    papers.upsert_paper(conn, {
        "s2_id": "p-unified", "title": "Unified Paper", "authors": ["A"],
        "year": 2026, "venue": "CoRL", "citation_count": 9, "arxiv_id": "2601.99999",
        "abstract": "A unified abstract.", "fields": {"fos": ["Robotics"]},
    })
    conn.execute(
        """INSERT INTO paper_insights
               (s2_id, arxiv_id, role, usage, keywords_json, comments_json,
                analyzed_at, model)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        ("p-unified", "2601.99999", "training_data", "直接用于训练",
         '["vla"]', '[{"text": "good data", "sentiment": "positive"}]',
         "2026-01-01T00:00:00Z", "test"),
    )
    conn.commit()
    papers.save_snapshot(conn, "2026-01-01", seed_citations=5,
                         citing_papers=1, citing_citations=9)

    listing = client.get("/api/v1/papers?role=training_data&min_citations=5").json()["data"]
    assert listing["total"] == 1
    assert listing["items"][0]["role"] == "training_data"
    assert listing["items"][0]["usage"] == "直接用于训练"
    paper_id = listing["items"][0]["id"]

    detail = client.get(f"/api/v1/papers/{paper_id}").json()["data"]
    assert detail["title"] == "Unified Paper"
    assert detail["abstract"] == "A unified abstract."
    assert detail["fields"]["fos"] == ["Robotics"]
    assert detail["role_label"] == "训练集"
    assert detail["sentiment_counts"] == {"positive": 1, "neutral": 0, "negative": 0}
    assert detail["has_insight"] is True
    assert detail["urls"]["arxiv"] == "https://arxiv.org/abs/2601.99999"
    assert detail["comments"][0]["sentiment"] == "positive"
    assert detail["keywords"] == ["vla"]

    snapshots = client.get("/api/v1/papers/snapshots").json()["data"]
    assert snapshots["items"][-1]["seed_citations"] == 5
    assert client.get("/api/v1/papers/stats").json()["data"]["insights"]["analyzed"] == 1

    missing = client.get("/api/v1/papers/999999")
    assert missing.status_code == 404
    assert missing.json()["code"] == 404


def test_unified_github_endpoints(client, monkeypatch):
    monkeypatch.setitem(config.settings.SOURCES["github"], "enabled", True)
    monkeypatch.setitem(config.settings.SOURCES["github"], "repo", "o/r")
    conn = connect()
    github.upsert_repo(conn, "o/r", {
        "stars": 12, "forks": 3, "watchers": 2, "open_issues": 1,
        "description": "demo", "topics": ["robotics"], "html_url": "https://github.com/o/r",
    })
    github.save_snapshot(conn, "o/r", "2026-01-01")
    github.replace_issues(conn, "o/r", [{
        "number": 7, "title": "Bug", "state": "open", "user": {"login": "dev"},
        "labels": [{"name": "bug"}], "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z", "html_url": "https://github.com/o/r/issues/7",
        "comments": 0,
    }])

    repo = client.get("/api/v1/github/repo").json()["data"]
    assert repo["stars"] == 12 and repo["issue_count"] == 1
    snapshots = client.get("/api/v1/github/snapshots").json()["data"]
    assert snapshots["items"][0]["stars"] == 12


def test_download_timeseries_contract(client):
    conn = connect()
    downloads.insert_metric(
        conn, source="huggingface", repo_id="org/a", downloads=100,
        fetched_at="2026-01-01T00:00:00Z",
    )
    downloads.insert_metric(
        conn, source="huggingface", repo_id="org/a", downloads=120,
        fetched_at="2026-01-02T00:00:00Z",
    )
    downloads.insert_metric(
        conn, source="modelscope", repo_id="org/a", downloads=50,
        fetched_at="2026-01-02T00:00:00Z",
    )

    data = client.get(
        "/api/v1/downloads/timeseries?until=2026-01-02&days=10"
    ).json()["data"]
    assert data["schemaVersion"] == 1
    assert data["timezone"] == config.settings.TIMEZONE
    assert data["requestedUntil"] == "2026-01-02"
    assert data["asOf"] == "2026-01-02"
    assert data["stale"] is False
    assert data["generatedAt"].endswith(("+08:00", "+00:00"))
    trend = data["trends"][0]
    assert trend["id"] == config.settings.SITE_ID
    assert trend["name"] == config.settings.SITE_NAME
    assert trend["total"] == 170
    assert trend["points"] == [
        {"date": "2026-01-01", "cumulative": 100},
        {"date": "2026-01-02", "cumulative": 170},
    ]
    assert {item["source"]: item["downloads"] for item in trend["latest"]} == {
        "huggingface": 120, "modelscope": 50,
    }

    stale = client.get(
        "/api/v1/downloads/timeseries?until=2026-01-03&days=10"
    ).json()["data"]
    assert stale["asOf"] == "2026-01-02"
    assert stale["requestedUntil"] == "2026-01-03"
    assert stale["stale"] is True

    cors = client.options(
        "/api/v1/downloads/timeseries",
        headers={
            "Origin": "https://koorye.github.io",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert cors.status_code == 200
    assert cors.headers.get("access-control-allow-origin") in {
        "*", "https://koorye.github.io",
    }


def test_paper_affiliations_in_api(client):
    conn = connect()
    papers.upsert_paper(conn, {
        "s2_id": "p-aff", "title": "Affiliation Paper", "authors": ["A"],
        "year": 2026, "venue": "ICRA", "citation_count": 3, "arxiv_id": "2601.88888",
    })
    papers.replace_affiliations(conn, "p-aff", [
        {"name": "Tsinghua University", "country_code": "CN", "method": "manual"},
        {"name": "Stanford University", "country_code": "US", "method": "manual"},
        {"name": "The University of Hong Kong", "country_code": "HK", "method": "manual"},
        {"name": "Massachusetts Institute of Technology", "country_code": "US", "method": "manual"},
    ])

    listing = client.get("/api/v1/papers?q=Affiliation").json()["data"]
    assert listing["total"] == 1
    item = listing["items"][0]
    assert len(item["affiliations"]) == 4
    assert item["country_codes"] == ["CN", "US", "HK"]
    assert item["affiliations"][0] == {
        "name": "Tsinghua University", "country_code": "CN",
        "country_name": "中国", "method": "manual",
    }

    detail = client.get(f"/api/v1/papers/{item['id']}").json()["data"]
    assert detail["country_codes"] == ["CN", "US", "HK"]

    assert paper_affiliations.classify_heuristic("HKUST (GZ)") == "CN"
    assert paper_affiliations.classify_heuristic("The University of Hong Kong") == "HK"
    assert paper_affiliations.classify_heuristic("Stanford University") == "US"
    assert paper_affiliations.classify_heuristic("Some Unknown Lab") == "ZZ"


def test_paper_roles_countries_export(client):
    conn = connect()
    papers.upsert_paper(conn, {
        "s2_id": "p-agg", "title": "Aggregate Paper", "authors": ["A", "B"],
        "year": 2026, "venue": "ICRA", "citation_count": 12, "arxiv_id": "2601.77777",
        "abstract": "Abstract for aggregate paper.", "fields": {"fos": ["Robotics"]},
    })
    conn.execute(
        """INSERT INTO paper_insights
               (s2_id, arxiv_id, role, usage, keywords_json, comments_json,
                analyzed_at, model)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        ("p-agg", "2601.77777", "base_data", "二次构建训练数据",
         '["robot data"]',
         '[{"text":"useful","sentiment":"positive"},{"text":"limited","sentiment":"negative"}]',
         "2026-01-01T00:00:00Z", "test"),
    )
    conn.commit()
    papers.replace_affiliations(conn, "p-agg", [
        {"name": "Tsinghua University", "country_code": "CN", "method": "manual"},
        {"name": "Stanford University", "country_code": "US", "method": "manual"},
        {"name": "The University of Hong Kong", "country_code": "HK", "method": "manual"},
    ])

    roles = client.get("/api/v1/papers/roles").json()["data"]
    assert roles["items"] == [{
        "role": "base_data", "role_label": "基础数据 / 二次构建",
        "role_label_en": "Base data / derived corpus", "papers": 1,
    }]

    countries = client.get("/api/v1/papers/countries").json()["data"]
    by_code = {item["country_code"]: item for item in countries["items"]}
    assert by_code["CN"]["papers"] == 1
    assert by_code["CN"]["unit_mentions"] == 1
    assert by_code["US"]["unit_mentions"] == 1
    assert countries["papers_with_affiliations"] == 1

    assert client.get("/api/v1/papers?country_code=US").json()["data"]["total"] == 1
    assert client.get("/api/v1/papers?has_insight=true").json()["data"]["total"] == 1
    assert client.get("/api/v1/papers?has_insight=false").json()["data"]["total"] == 0

    export = client.get("/api/v1/papers/export?format=csv")
    assert export.status_code == 200
    assert export.content.startswith(b"\xef\xbb\xbf")
    text = export.content.decode("utf-8-sig")
    assert "Aggregate Paper" in text
    assert "Tsinghua University=CN" in text

    exported = client.get("/api/v1/papers/export?format=json").json()["data"]
    assert exported["total"] == 1
    assert exported["items"][0]["sentiment_counts"]["negative"] == 1


def test_map_country_and_org_tree(client):
    post(client)
    post(client, name="Alice", email="alice@x.cn", country="US",
         organization="MIT", affiliation_type="university")
    post(client, name="Bob", email="bob@x.cn", country="US",
         organization="Acme", affiliation_type="company")
    dash = client.get("/api/v1/dashboard").json()["data"]
    by_country = {row["country"]: row for row in dash["by_country"]}
    assert by_country["CN"]["subjects"] == 1
    assert by_country["US"]["subjects"] == 2
    assert by_country["US"]["iso3"] == "USA"
    tree = {group["affiliation_type"]: group for group in dash["org_tree"]}
    assert tree["company"]["total_subjects"] == 1
    monthly = dash["registration_trend"]
    assert monthly and monthly[-1]["count"] == 3


def test_papers_section(client, monkeypatch):
    monkeypatch.setitem(config.settings.SOURCES["paper"], "enabled", True)
    monkeypatch.setitem(config.settings.SOURCES["paper"], "arxiv_id", "2511.17441")
    conn = connect()
    papers.set_meta(conn, "seed_paper", {"title": "Seed Paper", "url": "https://arxiv.org/abs/2511.17441"})
    papers.upsert_paper(conn, {
        "s2_id": "p1", "title": "A Citing Paper", "authors": ["A", "B"],
        "year": 2025, "venue": "ICRA", "citation_count": 7, "arxiv_id": "2501.00001",
        "fields": {"topics": ["robotics"]},
    })
    papers.upsert_paper(conn, {
        "s2_id": "p2", "title": "Another Paper", "authors": ["C"],
        "year": 2025, "venue": "ICRA", "citation_count": 3,
    })
    papers.save_snapshot(conn, "2026-01-01", seed_citations=10,
                         citing_papers=2, citing_citations=10)

    stats = client.get("/api/v1/papers/stats").json()["data"]
    assert stats["citing_papers"] == 2
    assert stats["seed"]["citation_count"] == 10
    assert stats["top_venues"][0] == {"venue": "ICRA", "count": 2}
    listed = client.get("/api/v1/papers?q=Citing").json()["data"]
    assert listed["total"] == 1
    assert listed["items"][0]["authors"] == ["A", "B"]

    dash = client.get("/api/v1/dashboard").json()["data"]
    assert dash["overview"]["paper"]["seed_citations"] == 10
    assert dash["papers"]["citing_papers"] == 2
    assert dash["features"]["paper"]["has_data"] is True


def test_paper_insights_section(client, monkeypatch):
    monkeypatch.setitem(config.settings.SOURCES["paper"], "enabled", True)
    monkeypatch.setitem(config.settings.SOURCES["paper"], "arxiv_id", "2511.17441")
    monkeypatch.setitem(
        config.settings.SOURCES["paper"], "insights",
        {"enabled": True, "llm_api_key": "test-key", "project_keyword": "MyProject"},
    )
    conn = connect()
    papers.upsert_paper(conn, {
        "s2_id": "p3", "title": "Using MyProject", "authors": ["X"],
        "year": 2026, "venue": "CoRL", "citation_count": 2, "arxiv_id": "2601.00001",
    })
    conn.execute(
        """INSERT INTO paper_insights
               (s2_id, arxiv_id, role, usage, keywords_json, comments_json,
                analyzed_at, model)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "p3", "2601.00001", "training_data", "用 MyProject 训练 VLA 策略",
            '["vla", "bimanual manipulation"]',
            '[{"text": "MyProject is diverse.", "sentiment": "positive"}]',
            "2026-01-01T00:00:00Z", "test",
        ),
    )
    conn.commit()

    data = client.get("/api/v1/papers/insights").json()["data"]
    assert data["analyzed"] == 1
    assert data["roles"] == [{"role": "training_data", "count": 1}]
    assert data["comments"][0]["sentiment"] == "positive"
    assert data["usages"][0]["usage"] == "用 MyProject 训练 VLA 策略"
    assert data["sentiments"] == {"positive": 1}

    dash = client.get("/api/v1/dashboard").json()["data"]
    assert dash["features"]["insights"]["has_data"] is True
    assert dash["overview"]["insights"]["analyzed"] == 1


def test_github_section(client, monkeypatch):
    monkeypatch.setitem(config.settings.SOURCES["github"], "enabled", True)
    monkeypatch.setitem(config.settings.SOURCES["github"], "repo", "o/r")
    conn = connect()
    github.upsert_repo(conn, "o/r", {
        "stars": 12, "forks": 3, "watchers": 2, "open_issues": 1,
        "description": "demo", "topics": ["robotics"], "html_url": "https://github.com/o/r",
    })
    github.save_snapshot(conn, "o/r", "2026-01-01")
    github.replace_issues(conn, "o/r", [{
        "number": 7, "title": "Bug", "state": "open", "user": {"login": "dev"},
        "labels": [{"name": "bug"}], "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z", "html_url": "https://github.com/o/r/issues/7",
        "comments": 0,
    }])

    dash = client.get("/api/v1/dashboard").json()["data"]
    assert dash["overview"]["github"]["stars"] == 12
    assert dash["github"]["issues"][0]["title"] == "Bug"
    assert dash["github"]["snapshots"][0]["stars"] == 12
    assert dash["features"]["github"]["has_data"] is True
