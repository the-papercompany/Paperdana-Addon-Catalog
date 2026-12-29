#!/usr/bin/env python3
"""Paperdana-Addon-Catalog 인덱스 빌더 및 PR 검증기 (표준 라이브러리 전용)."""

import argparse
import datetime
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
SOURCES_PATH = ROOT / "sources.json"
INDEX_PATH = ROOT / "catalog-index.json"

OFFICIAL_ORG = "the-papercompany"
OFFICIAL_AUTHORS = ("페이퍼컴퍼니", "PaperCompany")
VALID_SOURCES = ("official", "partner", "community")
VALID_TAG_MODES = ("prefixed", "standalone")

ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PREFIXED_TAG_RE = re.compile(r"^addon-([a-z][a-z0-9_]{1,31})-v(\d+\.\d+\.\d+)$")
STANDALONE_TAG_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
SHA256_RE = re.compile(r"\b([a-fA-F0-9]{64})\b")

ALLOWED_DOWNLOAD_HOSTS = {
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "api.github.com",
}
MAX_DOWNLOAD_BYTES = 150 * 1024 * 1024
MAX_DOC_CHARS = 60000


def _ver_tuple(ver: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in ver.split("."))


def _validate_https_host(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_DOWNLOAD_HOSTS:
        raise ValueError(f"허용되지 않는 다운로드 URL: {url}")


def _http_get(url: str, token: str = "", accept: str = "application/vnd.github+json", max_bytes: int = 10 * 1024 * 1024) -> bytes:
    headers = {
        "User-Agent": "Paperdana-Addon-Catalog-Builder/1.0",
        "Accept": accept,
    }
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if token and host in ("api.github.com", "github.com"):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"응답 크기 초과 ({max_bytes} bytes): {url}")
        return data


def validate_sources(raw: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise ValueError("sources.json의 schema_version은 1이어야 합니다.")
    addons = raw.get("addons")
    if not isinstance(addons, dict) or not addons:
        raise ValueError("sources.json의 addons가 비어 있습니다.")

    standalone_repos: Dict[str, str] = {}
    cleaned: Dict[str, Dict[str, Any]] = {}
    for aid, meta in addons.items():
        if not isinstance(aid, str) or not ID_RE.match(aid):
            raise ValueError(f"잘못된 애드온 ID: {aid!r}")
        if not isinstance(meta, dict):
            raise ValueError(f"{aid}: 항목은 객체여야 합니다.")

        src = str(meta.get("source") or "").strip().lower()
        repo = str(meta.get("repo") or "").strip()
        tag_mode = str(meta.get("tag_mode") or "standalone").strip().lower()
        verified_author = str(meta.get("verified_author") or "").strip()

        if src not in VALID_SOURCES:
            raise ValueError(f"{aid}: source는 {VALID_SOURCES} 중 하나여야 합니다 ({src!r}).")
        if not REPO_RE.match(repo):
            raise ValueError(f"{aid}: 잘못된 repo 형식 ({repo!r}).")
        if tag_mode not in VALID_TAG_MODES:
            raise ValueError(f"{aid}: tag_mode는 {VALID_TAG_MODES} 중 하나여야 합니다 ({tag_mode!r}).")

        is_official_org = repo.lower().startswith(f"{OFFICIAL_ORG.lower()}/")
        if src == "official" and not is_official_org:
            raise ValueError(f"{aid}: official 항목은 {OFFICIAL_ORG}/* 저장소여야 합니다 ({repo}).")
        if src != "official" and is_official_org:
            raise ValueError(f"{aid}: {OFFICIAL_ORG}/* 저장소는 official로만 등록할 수 있습니다.")
        if src == "partner" and not verified_author:
            raise ValueError(f"{aid}: partner 항목은 verified_author가 필수입니다.")

        if tag_mode == "standalone":
            rk = repo.lower()
            if rk in standalone_repos:
                raise ValueError(f"{aid}: standalone 저장소 중복 ({repo}, 기존: {standalone_repos[rk]}).")
            standalone_repos[rk] = aid

        entry: Dict[str, Any] = {"source": src, "repo": repo, "tag_mode": tag_mode}
        if verified_author:
            entry["verified_author"] = verified_author
        if meta.get("min_version"):
            entry["min_version"] = str(meta["min_version"]).strip()
        if meta.get("featured") is True:
            entry["featured"] = True
        cleaned[aid] = entry
    return cleaned


def fetch_releases(repo: str, token: str) -> List[Dict[str, Any]]:
    url = f"https://api.github.com/repos/{repo}/releases?per_page=50"
    raw = _http_get(url, token=token)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        return []
    return [r for r in data if isinstance(r, dict) and not r.get("draft") and not r.get("prerelease")]


def select_release(aid: str, tag_mode: str, releases: List[Dict[str, Any]]) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    matches: List[Tuple[Tuple[int, ...], str, str, Dict[str, Any]]] = []
    for rel in releases:
        tag = str(rel.get("tag_name") or "").strip()
        if tag_mode == "prefixed":
            m = PREFIXED_TAG_RE.match(tag)
            if not m or m.group(1) != aid:
                continue
            ver = m.group(2)
        else:
            m = STANDALONE_TAG_RE.match(tag)
            if not m:
                continue
            ver = m.group(1)
        matches.append((_ver_tuple(ver), ver, tag, rel))
    if not matches:
        return None
    matches.sort(key=lambda x: x[0], reverse=True)
    _, ver, tag, rel = matches[0]
    return ver, tag, rel


def pick_assets(aid: str, ver: str, rel: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    assets = [a for a in (rel.get("assets") or []) if isinstance(a, dict)]
    zips = [a for a in assets if str(a.get("name") or "").lower().endswith(".zip")]
    expected_zip = f"{aid}-{ver}.zip".lower()
    zip_asset = next((a for a in zips if str(a.get("name") or "").lower() == expected_zip), None)
    if not zip_asset and len(zips) == 1:
        zip_asset = zips[0]
    elif not zip_asset and zips:
        zip_asset = next((a for a in zips if aid in str(a.get("name") or "").lower()), zips[0])

    sha_asset = None
    if zip_asset:
        zname = str(zip_asset.get("name") or "").lower()
        sha_asset = next((a for a in assets if str(a.get("name") or "").lower() in (f"{zname}.sha256", f"{zname}.sha256sum", "sha256sums.txt")), None)

    manifest_asset = next((a for a in assets if str(a.get("name") or "").lower() == "addon.json"), None)
    return zip_asset, sha_asset, manifest_asset


def read_manifest_from_zip(zip_bytes: bytes, aid: str) -> Optional[Dict[str, Any]]:
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        candidates = [
            n for n in zf.namelist()
            if (n == "addon.json" or n.endswith("/addon.json")) and n.count("/") <= 1
        ]
        for name in sorted(candidates, key=len):
            data = json.loads(zf.read(name).decode("utf-8"))
            if isinstance(data, dict) and data.get("id") == aid:
                return data
    return None


def read_doc_from_zip(zip_bytes: bytes, aid: str, filename: str) -> str:
    """ZIP 패키지 루트 또는 <id>/ 하위에서 README.md/CHANGELOG.md 텍스트를 읽는다."""
    target = filename.lower()
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        candidates = [
            n for n in zf.namelist()
            if (n.lower() == target or n.lower().endswith(f"/{target}")) and n.count("/") <= 1
        ]
        # <aid>/<filename> 우선
        candidates.sort(key=lambda n: (0 if n.lower() == f"{aid.lower()}/{target}" else 1, len(n)))
        for name in candidates:
            try:
                text = zf.read(name).decode("utf-8", errors="replace").strip()
                if text:
                    return text[:MAX_DOC_CHARS]
            except Exception:
                continue
    return ""


def fetch_raw_doc(repo: str, tag: str, aid: str, tag_mode: str, filename: str) -> str:
    paths = [f"addons/{aid}/{filename}", filename] if tag_mode == "prefixed" else [filename]
    for p in paths:
        url = f"https://raw.githubusercontent.com/{repo}/{urllib.parse.quote(tag, safe='')}/{p}"
        try:
            text = _http_get(url, accept="text/plain", max_bytes=256 * 1024).decode("utf-8", errors="replace").strip()
            if text:
                return text[:MAX_DOC_CHARS]
        except Exception:
            continue
    return ""


def _extract_changelog_notes(body: str) -> str:
    """GitHub 릴리즈 본문에서 순수 변경 내역만 추출한다 (<!-- changelog --> 태그·sha256·JSON 블록 제거)."""
    raw = str(body or "").strip()
    m = re.search(r"<!--\s*changelog\s*-->\s*(.*?)\s*<!--\s*/changelog\s*-->", raw, re.S)
    if m:
        return m.group(1).strip()[:20000]
    raw = re.sub(r"\n?sha256:\s*[0-9a-fA-F]{64}.*\Z", "", raw, flags=re.S)
    return raw.strip()[:20000]


def _extract_changelog_section(changelog_text: str, version: str) -> str:
    """CHANGELOG.md 에서 지정 버전의 제목 줄(## ver — YYYY-MM-DD)과 본문을 함께 추출한다."""
    if not changelog_text or not version:
        return ""
    pattern = re.compile(rf"^##\s*\[?v?{re.escape(version)}\]?(?:\s|$).*$", re.M)
    m = pattern.search(changelog_text)
    if not m:
        return ""
    start = m.start()
    after_head = m.end()
    next_h = re.search(r"^##\s+", changelog_text[after_head:], re.M)
    body = changelog_text[start : after_head + next_h.start()] if next_h else changelog_text[start:]
    return body.strip()[:20000]


def fetch_raw_manifest(repo: str, tag: str, aid: str, tag_mode: str) -> Optional[Dict[str, Any]]:
    paths = [f"addons/{aid}/addon.json", "addon.json"] if tag_mode == "prefixed" else ["addon.json"]
    for p in paths:
        url = f"https://raw.githubusercontent.com/{repo}/{urllib.parse.quote(tag, safe='')}/{p}"
        try:
            data = json.loads(_http_get(url, accept="application/json", max_bytes=512 * 1024).decode("utf-8"))
            if isinstance(data, dict) and data.get("id") == aid:
                return data
        except Exception:
            continue
    return None


def build_index(sources: Dict[str, Dict[str, Any]], token: str, existing: Dict[str, Any]) -> Dict[str, Any]:
    prev_addons = existing.get("addons") if isinstance(existing.get("addons"), dict) else {}
    by_repo: Dict[str, List[str]] = {}
    for aid, meta in sources.items():
        by_repo.setdefault(meta["repo"], []).append(aid)

    repo_releases: Dict[str, Optional[List[Dict[str, Any]]]] = {}
    for repo in sorted(by_repo):
        try:
            repo_releases[repo] = fetch_releases(repo, token)
        except Exception as exc:
            print(f"[WARN] {repo} 릴리즈 조회 실패 (이전 항목 유지): {exc}", file=sys.stderr)
            repo_releases[repo] = None

    out_addons: Dict[str, Dict[str, Any]] = {}
    for aid in sorted(sources):
        meta = sources[aid]
        repo = meta["repo"]
        releases = repo_releases.get(repo)
        if releases is None:
            if aid in prev_addons:
                out_addons[aid] = prev_addons[aid]
            continue

        selected = select_release(aid, meta["tag_mode"], releases)
        if not selected:
            print(f"[WARN] {aid} ({repo}): 일치하는 릴리즈 태그 없음", file=sys.stderr)
            if aid in prev_addons:
                out_addons[aid] = prev_addons[aid]
            continue

        ver, tag, rel = selected
        zip_asset, sha_asset, manifest_asset = pick_assets(aid, ver, rel)
        if not zip_asset:
            print(f"[WARN] {aid}@{tag}: ZIP 에셋 없음", file=sys.stderr)
            if aid in prev_addons:
                out_addons[aid] = prev_addons[aid]
            continue

        download_url = str(zip_asset.get("browser_download_url") or "").strip()
        _validate_https_host(download_url)

        sha256 = ""
        if sha_asset and sha_asset.get("browser_download_url"):
            sha_url = str(sha_asset["browser_download_url"]).strip()
            _validate_https_host(sha_url)
            sha_text = _http_get(sha_url, accept="text/plain", max_bytes=64 * 1024).decode("utf-8", errors="ignore")
            m_sha = SHA256_RE.search(sha_text)
            if m_sha:
                sha256 = m_sha.group(1).lower()

        manifest: Optional[Dict[str, Any]] = None
        if manifest_asset and manifest_asset.get("browser_download_url"):
            m_url = str(manifest_asset["browser_download_url"]).strip()
            _validate_https_host(m_url)
            manifest = json.loads(_http_get(m_url, accept="application/json", max_bytes=512 * 1024).decode("utf-8"))
        if not manifest:
            manifest = fetch_raw_manifest(repo, tag, aid, meta["tag_mode"])

        zip_bytes: Optional[bytes] = None
        if not sha256 or not manifest:
            zip_bytes = _http_get(download_url, accept="application/octet-stream", max_bytes=MAX_DOWNLOAD_BYTES)
            if not sha256:
                sha256 = hashlib.sha256(zip_bytes).hexdigest()
            if not manifest:
                manifest = read_manifest_from_zip(zip_bytes, aid)

        if not isinstance(manifest, dict) or manifest.get("id") != aid:
            raise ValueError(f"{aid}@{tag}: 유효한 addon.json을 찾을 수 없거나 id가 불일치합니다.")

        author = str(manifest.get("author") or "").strip()
        if meta["source"] == "official" and author not in OFFICIAL_AUTHORS:
            raise ValueError(f"{aid}@{tag}: official 애드온의 author가 공식 제작자가 아닙니다 ({author!r}).")
        if meta["source"] == "partner" and author != meta.get("verified_author"):
            raise ValueError(f"{aid}@{tag}: partner 애드온의 author({author!r})가 verified_author({meta.get('verified_author')!r})와 다릅니다.")

        readme_text = fetch_raw_doc(repo, tag, aid, meta["tag_mode"], "README.md")
        changelog_text = fetch_raw_doc(repo, tag, aid, meta["tag_mode"], "CHANGELOG.md")
        if (not readme_text or not changelog_text):
            if zip_bytes is None:
                try:
                    zip_bytes = _http_get(download_url, accept="application/octet-stream", max_bytes=MAX_DOWNLOAD_BYTES)
                except Exception:
                    zip_bytes = b""
            if zip_bytes:
                if not readme_text:
                    readme_text = read_doc_from_zip(zip_bytes, aid, "README.md")
                if not changelog_text:
                    changelog_text = read_doc_from_zip(zip_bytes, aid, "CHANGELOG.md")

        notes_text = _extract_changelog_notes(str(rel.get("body") or ""))
        if changelog_text and not re.match(r"^##\s+", notes_text):
            sec = _extract_changelog_section(changelog_text, ver)
            if sec:
                notes_text = sec
        if not notes_text and changelog_text:
            notes_text = changelog_text[:20000]

        entry: Dict[str, Any] = {
            "source": meta["source"],
            "repo": repo,
            "version": ver,
            "tag": tag,
            "download_url": download_url,
            "sha256": sha256,
            "size": int(zip_asset.get("size") or 0),
            "published_at": str(rel.get("published_at") or ""),
            "notes": notes_text,
            "manifest": manifest,
        }
        if readme_text:
            entry["readme"] = readme_text
        if changelog_text:
            entry["changelog"] = changelog_text
        if meta.get("verified_author"):
            entry["verified_author"] = meta["verified_author"]
        if meta.get("min_version"):
            entry["min_version"] = meta["min_version"]
        if meta.get("featured") is True:
            entry["featured"] = True
        out_addons[aid] = entry

    generated_at = existing.get("generated_at") or ""
    if out_addons != prev_addons or not generated_at:
        generated_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "schema_version": 1,
        "generated_at": generated_at,
        "addons": out_addons,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--validate-only", action="store_true", help="sources.json 스키마·보안 규칙만 검증")
    args = parser.parse_args()

    raw_sources = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    sources = validate_sources(raw_sources)
    print(f"[OK] sources.json 검증 통과 ({len(sources)}개 애드온)")
    if args.validate_only:
        return 0

    existing: Dict[str, Any] = {}
    if INDEX_PATH.is_file():
        try:
            existing = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    result = build_index(sources, token, existing)
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if not INDEX_PATH.is_file() or INDEX_PATH.read_text(encoding="utf-8") != rendered:
        INDEX_PATH.write_text(rendered, encoding="utf-8")
        print(f"[OK] catalog-index.json 갱신 완료 ({len(result['addons'])}개 항목)")
    else:
        print("[OK] 변경 사항 없음 (catalog-index.json 유지)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
