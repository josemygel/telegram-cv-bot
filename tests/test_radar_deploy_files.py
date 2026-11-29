"""Guards for the deployment files of the optional search tool (production is a read-only image)."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
VARS = ("RADAR_DIR", "RADAR_TIMEOUT_S", "RADAR_DAILY_TIME", "JOB_RADAR_DB", "JOB_RADAR_AI",
        "JOB_RADAR_AI_DAILY_BUDGET_EUR", "ANTHROPIC_API_KEY", "JOB_RADAR_DECISIONS_URL", "JOB_RADAR_DECISIONS_TOKEN")


def test_extras_folder_ships_empty_and_is_tracked():
    assert (ROOT / "extras" / ".gitkeep").is_file() and (ROOT / "extras" / "README.md").is_file()
    assert {p.name for p in (ROOT / "extras").iterdir()} == {".gitkeep", "README.md"}  # nothing private


def test_dockerfile_copies_extras_and_dockerignore_does_not_exclude_it():
    assert re.search(r"^COPY extras/ \./extras/$", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
    ignored = [ln.strip() for ln in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()]
    assert not any(ln.strip("/").startswith("extras") for ln in ignored)
    gitignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "extras" not in gitignored


def test_compose_gets_no_new_volume_or_port_for_the_tool():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    bot = compose["services"]["bot"]
    assert sorted(bot["volumes"]) == sorted(["./data:/app/data", "./cv:/app/cv", "whisper-models:/models"])
    assert len(bot["ports"]) == 1  # only the pre-existing decisions endpoint
    assert bot["read_only"] is True
    assert not any("RADAR" in k for k in bot.get("environment", {}))  # everything arrives through env_file


def test_env_example_documents_every_variable():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for var in VARS:
        assert re.search(rf"^#?\s*{var}=", text, re.M), var
    for line in text.splitlines():  # placeholders only, never a real secret
        if re.match(r"#?\s*(JOB_RADAR_DECISIONS_TOKEN|ANTHROPIC_API_KEY)=", line):
            assert line.split("=", 1)[1].split("#")[0].strip() == ""


def test_requirements_have_job_queue_extra_tzdata_and_a_single_anthropic():
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert any(ln.startswith("python-telegram-bot[job-queue]") for ln in lines)
    assert any(ln.startswith("tzdata") for ln in lines)
    assert len([ln for ln in lines if ln.startswith("anthropic")]) == 1


def test_version_and_changelog_agree():
    from src.version import __version__
    assert tuple(int(x) for x in __version__.split(".")) >= (1, 5, 0)
    assert f"## [{__version__}]" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_deploy_doc_lists_the_env_lines_and_checks():
    text = (ROOT / "DEPLOY.md").read_text(encoding="utf-8")
    for needle in ("JOB_RADAR_DB=/app/data/radar.db", "RADAR_DAILY_TIME", "/radar", "Radar integration on", "Destroy"):
        assert needle in text
    assert "ssh" not in text.split("Herramienta de búsqueda externa")[1].split("### Hardening")[0].lower()
