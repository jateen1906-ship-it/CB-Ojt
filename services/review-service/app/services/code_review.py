"""Zip validation/extraction and AI (or static fallback) code review for uploaded submissions."""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath

import httpx

from app.core.exceptions import ValidationError
from app.core.logging import get_logger

logger = get_logger("services.code_review")

MAX_FILES = 2000
MAX_UNCOMPRESSED = 60 * 1024 * 1024
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".idea", ".vscode"}
TEXT_EXT = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs", ".c", ".h", ".cpp",
    ".hpp", ".swift", ".scala", ".sql", ".sh", ".yml", ".yaml", ".json", ".toml", ".md", ".html", ".css", ".scss",
    ".vue", ".svelte", ".dart", ".txt", ".cfg", ".ini", ".env", ".dockerfile",
}
SECRET_PATTERNS = [
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key"),
    (re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"), "Private key"),
    (re.compile(r"ghp_[A-Za-z0-9]{36}"), "GitHub token"),
    (re.compile(r"sk_live_[A-Za-z0-9]{16,}"), "Live payment secret key"),
    (re.compile(r"(?i)(password|secret|api[_-]?key)\s*[:=]\s*['\"][^'\"]{8,}['\"]"), "Hard-coded credential"),
]


@dataclass
class ExtractedFile:
    path: str
    data: bytes


def extract_zip(raw: bytes) -> list[ExtractedFile]:
    """Validate a zip upload and return its files with safe, normalised paths."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ValidationError("The upload is not a valid .zip file.") from exc

    infos = [i for i in zf.infolist() if not i.is_dir()]
    if not infos:
        raise ValidationError("The zip file is empty.")
    if len(infos) > MAX_FILES:
        raise ValidationError(f"The zip has too many files (max {MAX_FILES}).")
    if sum(i.file_size for i in infos) > MAX_UNCOMPRESSED:
        raise ValidationError("The zip is too large once extracted.")

    files: list[ExtractedFile] = []
    for info in infos:
        name = info.filename.replace("\\", "/")
        parts = PurePosixPath(name).parts
        if name.startswith("/") or ".." in parts or (parts and ":" in parts[0]):
            raise ValidationError("The zip contains unsafe file paths.")
        if any(p in SKIP_DIRS or p == "__MACOSX" for p in parts) or parts[-1] == ".DS_Store":
            continue
        files.append(ExtractedFile(path=name, data=zf.read(info)))

    # Drop a single shared top-level folder (e.g. "project-main/").
    tops = {f.path.split("/", 1)[0] for f in files}
    if len(tops) == 1 and all("/" in f.path for f in files):
        files = [ExtractedFile(path=f.path.split("/", 1)[1], data=f.data) for f in files]
    if not files:
        raise ValidationError("The zip has no source files after removing build/dependency folders.")
    return files


def _is_text(f: ExtractedFile) -> bool:
    suffix = PurePosixPath(f.path).suffix.lower()
    name = PurePosixPath(f.path).name.lower()
    return (suffix in TEXT_EXT or name in {"dockerfile", "makefile"}) and b"\x00" not in f.data[:2048]


def static_review(files: list[ExtractedFile], spec: str) -> dict:
    """Deterministic review used when no AI key is configured (or the AI call fails)."""
    text_files = [f for f in files if _is_text(f)]
    secrets: list[str] = []
    todos = 0
    lines = 0
    for f in text_files:
        body = f.data.decode("utf-8", errors="ignore")
        lines += body.count("\n") + 1
        todos += len(re.findall(r"\b(TODO|FIXME|HACK)\b", body))
        for pattern, label in SECRET_PATTERNS:
            if pattern.search(body):
                secrets.append(f"{label} in {f.path}")
    has_tests = any(re.search(r"(^|/)(tests?|__tests__|spec)(/|$)|[._-](test|spec)\.", f.path) for f in files)
    langs = sorted({PurePosixPath(f.path).suffix.lower() for f in text_files if PurePosixPath(f.path).suffix})

    score = 80
    findings: list[str] = []
    if secrets:
        score -= 40
        findings.append("Possible secrets committed to the code.")
    if not has_tests:
        score -= 15
        findings.append("No automated tests found in the upload.")
    if todos:
        score -= min(10, todos)
        findings.append(f"{todos} TODO/FIXME markers left in the code.")
    score = max(0, min(100, score))
    recommendation = "SECURITY_ALERT" if secrets else ("APPROVED_FOR_RELEASE" if score >= 70 else "REVISION_REQUIRED")
    return {
        "engine": "static",
        "score": score,
        "recommendation": recommendation,
        "summary": (
            f"Automated static check of {len(files)} files ({lines} lines; {', '.join(langs[:8]) or 'no source'}). "
            "Set GEMINI_API_KEY on the review service for a full AI review against the project requirements."
        ),
        "findings": findings,
        "security_issues": secrets[:20],
        "has_tests": has_tests,
        "file_count": len(files),
    }


def _bundle(files: list[ExtractedFile], budget: int = 120_000) -> str:
    out: list[str] = []
    used = 0
    for f in sorted((f for f in files if _is_text(f)), key=lambda f: len(f.data)):
        body = f.data.decode("utf-8", errors="ignore")
        chunk = f"\n### {f.path}\n{body[:20_000]}"
        if used + len(chunk) > budget:
            out.append(f"\n### {f.path}\n[omitted for length]")
            continue
        out.append(chunk)
        used += len(chunk)
    return "".join(out)


async def ai_review(
    files: list[ExtractedFile], *, spec: str, api_key: str | None, model: str
) -> dict:
    """Review the code with Gemini against the project spec; fall back to a static review."""
    base = static_review(files, spec)
    if not api_key:
        return base
    prompt = (
        "You are reviewing a freelancer's code delivery for a client. Compare the code to the project "
        "requirements and reply ONLY with JSON of the form "
        '{"score": 0-100, "recommendation": "APPROVED_FOR_RELEASE"|"REVISION_REQUIRED"|"SECURITY_ALERT", '
        '"summary": "2-4 sentences for a non-technical client", "findings": ["..."], "security_issues": ["..."]}.\n\n'
        f"PROJECT REQUIREMENTS:\n{spec[:6000]}\n\nCODE:{_bundle(files)}"
    )
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            res = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": api_key},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
                },
            )
        res.raise_for_status()
        text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
        data = json.loads(text)
        rec = str(data.get("recommendation", "")).upper()
        if rec not in {"APPROVED_FOR_RELEASE", "REVISION_REQUIRED", "SECURITY_ALERT"}:
            rec = base["recommendation"]
        return {
            **base,
            "engine": "gemini",
            "score": max(0, min(100, int(data.get("score", base["score"])))),
            "recommendation": rec,
            "summary": str(data.get("summary") or base["summary"])[:2000],
            "findings": [str(x)[:500] for x in (data.get("findings") or [])][:20],
            "security_issues": list(
                dict.fromkeys([str(x)[:500] for x in (data.get("security_issues") or [])] + base["security_issues"])
            )[:20],
        }
    except Exception as exc:  # network, quota, or parse problems never block the submission
        logger.warning("AI review failed; using static review: %s", type(exc).__name__)
        return {**base, "summary": base["summary"] + " (AI review was unavailable.)"}
