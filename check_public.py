"""Inspect staged publication files without printing matches."""
import re
import subprocess
from urllib.parse import urlsplit

FILES = {
    ".gitignore",
    ".gitattributes",
    ".githooks/pre-commit",
    "README.md",
    "AGENTS.md",
    "guide.md",
    "SD-TEST-001 - incident.md",
    "sd_client.py",
    "sd_images.py",
    "windows_ocr.ps1",
    "test_sd_images.py",
    "setup_agent.py",
    "check_public.py",
    "sd_candidates.py",
    "sd_mentions.py",
    "test_sd_mentions.py",
    "sd_queue.py",
    "test_sd_queue.py",
    "sd_note_delivery.py",
    "sd_worker.py",
    "sd_quality.py",
    "test_sd_quality.py",
    "telegram_delivery.py",
    "test_sd_brief.py",
    "test_setup.py",
    "incident_token_usage.py",
    "run_sd_worker.ps1",
}
HOSTS = {"example.org", "example.com", "api.telegram.org", "127.0.0.1"}
PATTERNS = [
    r"(?i)https?://[^\s/\\'\"<>]+",
    r"(?i)\b(?:[a-z0-9-]+\.)+(?:ru|com|org|net|local|corp|internal|io)\b",
]
SECRET = re.compile(
    r"(?im)-----" r"BEGIN [^\n]*PRIVATE KEY|[0-9]{5,}:[\w-]{25,}|"
    r"\b(?:github_pat_|ghp_|sk-)[\w-]{15,}|[a-z0-9+/=_-]{80,}|"
    r"""(?:password|api_key|secret|token)["']?\s*[:=]\s*["'][^"'\n]{8,}["']|"""
    r"\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|"
    r"\bSD-(?!(?:10001|10002)\b)\d{4,}\b|"
    r"\b(?!127\.0\.0\.1\b)(?:\d{1,3}\.){3}\d{1,3}\b"
)


def check():
    names = subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0")[:-1]
    if set(names) != FILES:
        raise SystemExit("Unexpected file list. Review staged files.")
    for name in names:
        data = subprocess.check_output(["git", "show", ":" + name]).decode("utf8")
        for number, line in enumerate(data.splitlines(), 1):
            hosts = {urlsplit(x.split(":[", 1)[0]).hostname for x in re.findall(PATTERNS[0], line.replace(r"\.", "."))}
            hosts.update(x.lower() for x in re.findall(PATTERNS[1], line))
            if hosts - HOSTS or SECRET.search(line):
                raise SystemExit(f"Review before publication: {name}, line {number}")
    print(f"Checked {len(names)} staged files.")


if __name__ == "__main__":
    check()
