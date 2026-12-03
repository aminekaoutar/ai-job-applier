"""GitHub repos feed the profile (projects, every technology, fields), and the search / scoring use it."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import github_import as gi  # noqa: E402
import job_finder as jf  # noqa: E402
import profile_store as ps  # noqa: E402


def repo(name, skills, readme="", evidence=()):
    return {"repo": name, "name": gi.pretty_name(name), "url": f"https://github.com/u/{name}", "description": "",
            "languages": ["Python"], "topics": [], "skills": skills, "readme": readme, "stars": 0,
            "created": "2026-01", "pushed": "2026-11", "has_content": True, "evidence": {e: [] for e in evidence}}


DATA_LAKE = repo("data-lake", ["Python", "PySpark", "Docker"], "A medallion data lake on HDFS with Delta Lake.", ["HDFS"])
URBAN = repo("UrbanHub", ["Python", "Spark", "AWS", "FastAPI", "MinIO", "SQLAlchemy", "DuckDB", "Superset", "Jupyter",
                          "Plotly", "SciPy", "Seaborn", "pytest", "Vue", "Git", "Linux", "Kafka"])
RAG = repo("rag-app", ["Python", "LangChain", "FAISS"], "Retrieval augmented generation app.")


class DomainSkills(unittest.TestCase):
    def test_fields_follow_the_technologies(self):
        self.assertIn("Data Engineering", gi.domain_skills([DATA_LAKE]))
        self.assertIn("ETL", gi.domain_skills([DATA_LAKE]))  # "data lake" in the README
        self.assertIn("IA générative", gi.domain_skills([RAG]))
        self.assertIn("Cloud", gi.domain_skills([URBAN]))
        self.assertEqual(gi.domain_skills([repo("site", ["HTML", "CSS"])]), [])


class SyncProfile(unittest.TestCase):
    def test_new_repos_added_existing_wording_kept_every_technology_listed(self):
        profile = ps.normalize_profile({
            "basics": {"name": "A", "github": "github.com/u"}, "skills": ["Python"],
            "projects": [{"name": "Rag app", "role": "GitHub", "url": "https://github.com/u/rag-app",
                          "bullets": ["My own wording."], "skills": ["LangChain"]}]})
        with mock.patch.object(gi, "fetch_repos", return_value=[DATA_LAKE, URBAN, RAG]):
            profile, counts = gi.sync_profile(profile, "u", use_claude=False)
        names = [p["name"] for p in profile["projects"]]
        self.assertIn("UrbanHub", names)
        self.assertEqual(sorted(counts["new_repos"]), ["UrbanHub", "data-lake"])
        rag = next(p for p in profile["projects"] if p["name"] == "Rag app")
        self.assertEqual(rag["bullets"], ["My own wording."])  # never rewritten
        self.assertIn("FAISS", rag["skills"])                  # but gains the repo's technologies
        for s in ("AWS", "Kafka", "Data Engineering", "HDFS", "PySpark"):
            self.assertIn(s, profile["skills"])                # every technology, beyond 16 per project
        self.assertEqual(len({s.lower() for s in profile["skills"]}), len(profile["skills"]))


class ScoringAndSearch(unittest.TestCase):
    PROFILE = ps.normalize_profile({"basics": {"name": "A", "headline": "Développeur IA"},
                                    "experience": [{"title": "Développeur IA", "company": "X"}],
                                    "skills": ["Python", "PySpark", "Data Engineering", "LangChain", "RAG", "LLM"]})

    def test_data_engineer_titles_fit_without_that_past_title(self):
        t, tg = ps.profile_terms(self.PROFILE), ps.target_words(self.PROFILE)
        self.assertGreaterEqual(ps.match_job(t, tg, "Data Engineer H/F")["score"], 60)
        self.assertGreaterEqual(ps.match_job(t, tg, "AI Engineer")["score"], 60)
        self.assertLess(ps.match_job(t, tg, "Gestionnaire locatif")["score"], 20)

    def test_queries_cover_the_fields(self):
        q = ps.search_queries(self.PROFILE)
        self.assertIn("data engineer", q)
        self.assertIn("AI engineer", q)

    def test_rescore_revives_offers_that_now_fit(self):
        with tempfile.TemporaryDirectory() as d:
            seen = Path(d) / "seen_jobs.json"
            seen.write_text(json.dumps({"seen": {
                "a": {"title": "Data Engineer H/F", "fit": "low", "status": "skipped"},
                "b": {"title": "Gestionnaire locatif", "fit": "low", "status": "skipped"}}}), encoding="utf-8")
            out = jf.rescore_seen(self.PROFILE, seen)
            jobs = json.loads(seen.read_text())["seen"]
        self.assertEqual(out["revived"], 1)
        self.assertEqual(jobs["a"]["status"], "new")
        self.assertEqual(jobs["a"]["fit"], "high")
        self.assertEqual(jobs["b"]["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
