"""Application Kit tests (merged from resume-agent). LLM is mocked: no network, no keys."""
import io
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")

import docx
from fastapi.testclient import TestClient

from app import application_kit, llm
from app.db import Base, Document, SessionLocal, engine
from app.main import app

Base.metadata.create_all(engine)
client = TestClient(app)
client.__enter__()

RESUME = "Asha Rao\nSkills: Python, FastAPI, SQL\nProject: churn model, 91% accuracy\n"
JD = "Python Developer at Acme. Needs Python, FastAPI, Docker. Build REST APIs."


def fake_call(system, user, max_tokens=2500):
    if "Tailoring" in system:
        assert "churn model" in user and "<job_description>" in user  # resume + JD both passed
        return "```markdown\n# Asha Rao\n- Python, FastAPI\n\n## Gaps to address\n- Docker\n```"
    if "Cover Letter" in system:
        assert "Gaps to address" in user  # tailored resume is the context
        return "# Cover Letter\nDear Acme team, my FastAPI work fits this role."
    if "Interview Coach" in system:
        assert "Gaps to address" in user
        return "# Interview Prep\n1. Explain FastAPI dependency injection.\n- Study Docker basics"
    raise AssertionError(f"unexpected agent: {system[:80]}")


def mock_llm(monkeypatch):
    monkeypatch.setattr(llm.settings, "llm_api_key", "test")
    monkeypatch.setattr(llm, "_call", fake_call)


def test_kit_generates_all_three_parts(monkeypatch):
    mock_llm(monkeypatch)
    r = client.post("/api/application-kit", json={"resume_text": RESUME, "job_description": JD})
    assert r.status_code == 200, r.text
    kit = r.json()
    assert kit["tailored_resume"].startswith("# Asha Rao")  # code fence stripped
    assert "Docker" in kit["tailored_resume"]
    assert "Acme" in kit["cover_letter"]
    assert "Interview Prep" in kit["interview_prep"]
    assert kit["agents"] == ["Resume Tailoring Specialist", "Cover Letter Writer", "Interview Coach"]
    assert kit["saved"] is False  # no tracked job given


def test_kit_parts_subset_still_tailors_first(monkeypatch):
    mock_llm(monkeypatch)
    r = client.post("/api/application-kit",
                    json={"resume_text": RESUME, "job_description": JD, "parts": ["interview"]})
    assert r.status_code == 200, r.text
    kit = r.json()
    assert "interview_prep" in kit and "tailored_resume" not in kit and "cover_letter" not in kit
    bad = client.post("/api/application-kit",
                      json={"resume_text": RESUME, "job_description": JD, "parts": ["nope"]})
    assert bad.status_code == 422


def test_kit_requires_resume_jd_and_llm_key(monkeypatch):
    mock_llm(monkeypatch)
    assert client.post("/api/application-kit", json={"resume_text": RESUME}).status_code == 422
    assert client.post("/api/application-kit", json={"job_id": 999999}).status_code == 404
    monkeypatch.setattr(llm.settings, "llm_api_key", "")
    r = client.post("/api/application-kit", json={"resume_text": RESUME, "job_description": JD})
    assert r.status_code == 503 and "LLM_API_KEY" in r.json()["detail"]


def test_kit_saved_to_tracked_application(monkeypatch):
    mock_llm(monkeypatch)
    client.post("/api/jobs/refresh")
    job = client.get("/api/jobs").json()[0]
    created = client.post("/api/applications", json={"job_id": job["id"]})
    assert created.status_code in (201, 409)  # may already be tracked by earlier tests
    r = client.post("/api/application-kit", json={"job_id": job["id"], "resume_text": RESUME})
    assert r.status_code == 200, r.text
    assert r.json()["saved"] is True
    with SessionLocal() as db:
        kinds = {d.kind for d in db.query(Document)
                 .filter(Document.application_id == r.json()["application_id"])}
    assert {"tailored_resume", "cover_letter", "interview_prep"} <= kinds
    # regenerating replaces the kit documents instead of piling up duplicates
    client.post("/api/application-kit", json={"job_id": job["id"], "resume_text": RESUME})
    with SessionLocal() as db:
        docs = db.query(Document).filter(
            Document.application_id == r.json()["application_id"],
            Document.kind == "tailored_resume").all()
    assert len(docs) == 1


def test_docx_export_round_trip():
    r = client.post("/api/application-kit/export.docx",
                    json={"markdown": "# Asha Rao\n- Python\n- FastAPI\n1. First\nPlain line",
                          "filename": "tailored resume!"})
    assert r.status_code == 200, r.text
    assert "wordprocessingml" in r.headers["content-type"]
    assert 'filename="tailored resume_.docx"' in r.headers["content-disposition"]
    d = docx.Document(io.BytesIO(r.content))
    texts = [p.text for p in d.paragraphs]
    assert "Asha Rao" in texts and "Python" in texts and "First" in texts and "Plain line" in texts
    assert client.post("/api/application-kit/export.docx", json={"markdown": "   "}).status_code == 422


def test_clean_md_and_docx_bytes_units():
    assert application_kit.clean_md("```markdown\n# Hi\n```") == "# Hi"
    d = docx.Document(io.BytesIO(application_kit.md_to_docx_bytes("## Skills\n- **Python**")))
    assert [p.text for p in d.paragraphs] == ["Skills", "Python"]


def test_kit_behind_auth_gate(monkeypatch):
    from app import auth
    monkeypatch.setattr(auth.settings, "app_password", "pw")
    c = TestClient(app)
    assert c.post("/api/application-kit", json={"resume_text": RESUME, "job_description": JD}).status_code == 401
    assert c.post("/api/application-kit/export.docx", json={"markdown": "# x"}).status_code == 401
    auth._attempts.clear()
