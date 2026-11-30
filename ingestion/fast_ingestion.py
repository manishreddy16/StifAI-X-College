from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ingestion.index_publisher import ensure_ingestion_enabled

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
RAW = DATA / "raw_fast"
PROCESSED = DATA / "processed_fast"
REPORTS = DATA / "reports"
INVENTORY = DATA / "fast_active_sources.json"
BASE_URL = "https://svce.edu.in/"
ALLOWED_HOSTS = {"svce.edu.in", "www.svce.edu.in"}
MAX_WORKERS = 4
TIMEOUT = 15
MAX_URLS = 300


@dataclass
class DiscoveryResult:
    start_url: str
    found_urls: list[str] = field(default_factory=list)
    visited_pages: list[str] = field(default_factory=list)
    pending_urls: list[str] = field(default_factory=list)
    request_errors: list[dict[str, str]] = field(default_factory=list)
    cap_reached: bool = False
    complete: bool = False
    rejected_urls: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class FastIngestionActivationError(RuntimeError):
    """Post-index inventory activation failed; report carries rollback metadata."""

    def __init__(self, message: str, report: dict[str, Any]):
        super().__init__(message)
        self.report = report


def make_session():
    session = requests.Session()
    retry = Retry(total=3, connect=3, read=2, status=2, backoff_factor=0.5,
                  status_forcelist=[429, 500, 502, 503, 504],
                  allowed_methods=frozenset(["GET"]), respect_retry_after_header=True)
    adapter = HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=8)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": "STIF-SVCE-KnowledgeBot/0.3"})
    return session


def normalize_url(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in ALLOWED_HOSTS:
        return None
    if parsed.username or parsed.password:
        return None
    return url.split("#", 1)[0]


def discover_urls(start_url: str = BASE_URL, *, max_pages: int = MAX_URLS,
                  seed_urls: list[str] | None = None,
                  session: Any | None = None, session_factory: Callable = make_session,
                  sleep_seconds: float = 0) -> DiscoveryResult:
    """Crawl linked HTML pages and expose enough state to prove completeness."""
    normalized_start = normalize_url(start_url)
    if normalized_start is None:
        raise ValueError("start_url must be an allowed SVCE HTTP(S) URL")
    client = session or session_factory()
    found = {normalized_start}
    queue = [normalized_start]
    visited: list[str] = []
    errors: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    for seed in seed_urls or []:
        normalized = normalize_url(seed)
        if normalized is None:
            rejected.append({"source_url": normalized_start, "url": seed,
                             "reason": "outside_svce_edu_in_scope"})
        elif normalized not in found:
            found.add(normalized)
            queue.append(normalized)
    try:
        while queue and len(visited) < max(1, max_pages):
            current = queue.pop(0)
            if current in visited:
                continue
            visited.append(current)
            try:
                response = client.get(current, timeout=TIMEOUT)
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").lower()
                if "html" not in content_type:
                    errors.append({"url": current, "error_type": "NonHtmlTraversalPage"})
                    continue
                soup = BeautifulSoup(response.text, "html.parser")
                for anchor in soup.select("a[href]"):
                    joined = urljoin(current, anchor["href"])
                    link = normalize_url(joined)
                    if not link or link in found:
                        if not link and joined.startswith(("http://", "https://")):
                            rejected.append({"source_url": current, "url": joined,
                                             "reason": "outside_svce_edu_in_scope"})
                        continue
                    found.add(link)
                    path = urlparse(link).path.lower()
                    if not path.endswith((".pdf", ".jpg", ".jpeg", ".png", ".gif", ".zip", ".mp4", ".mp3")):
                        queue.append(link)
            except Exception as exc:
                errors.append({"url": current, "error_type": type(exc).__name__})
            if sleep_seconds:
                time.sleep(sleep_seconds)
    finally:
        if session is None:
            client.close()
    cap_reached = bool(queue and len(visited) >= max(1, max_pages))
    complete = bool(visited and visited[0] == normalized_start and len(found) > 1
                    and not queue and not errors and not cap_reached)
    return DiscoveryResult(normalized_start, sorted(found), visited, list(queue), errors,
                           cap_reached, complete, rejected)


def extract_pdf(content: bytes) -> str:
    import io
    reader = PdfReader(io.BytesIO(content))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _read_cache(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("text"), str) and payload["text"].strip():
            expected = payload.get("extraction_sha256")
            if expected and hashlib.sha256(payload["text"].encode("utf-8")).hexdigest() != expected:
                return None
            return payload
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _has_verified_extraction(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    text = payload.get("text")
    expected = payload.get("extraction_sha256")
    return (
        isinstance(text, str)
        and isinstance(expected, str)
        and re.fullmatch(r"[0-9a-f]{64}", expected) is not None
        and hashlib.sha256(text.encode("utf-8")).hexdigest() == expected
    )


def download_document(url: str, *, processed_dir: str | Path = PROCESSED,
                     raw_dir: str | Path | None = None,
                     session: Any | None = None, session_factory: Callable = make_session) -> dict[str, Any]:
    client = session or session_factory()
    doc_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:18]
    output_path = Path(processed_dir) / f"{doc_id}.json"
    previous = _read_cache(output_path)
    headers: dict[str, str] = {}
    previous_extraction_verified = _has_verified_extraction(previous)
    if previous and previous_extraction_verified:
        if previous.get("etag"):
            headers["If-None-Match"] = previous["etag"]
        if previous.get("last_modified"):
            headers["If-Modified-Since"] = previous["last_modified"]
    try:
        response = client.get(url, timeout=TIMEOUT, headers=headers)
        fetched_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if response.status_code == 304 and previous and previous_extraction_verified:
            refreshed = dict(previous)
            refreshed["last_checked_at"] = fetched_at
            _atomic_json(output_path, refreshed)
            return {"status": "cached", "url": url, "reason": "not_modified",
                    "http_status": response.status_code, "final_url": getattr(response, "url", url),
                    "fetched_at": fetched_at, "content_type": response.headers.get("content-type", "")}
        if response.status_code == 304:
            return {"status": "failed", "url": url, "reason": "unverified_cache_not_modified",
                    "http_status": response.status_code, "last_known_good_retained": bool(previous)}
        response.raise_for_status()
        # Redirects may stay within the SVCE source boundary, but content
        # fetched from an external redirect target is never admitted to the
        # SVCE registry/index under the original URL.
        from api.source_registry import canonicalize_url
        try:
            canonicalize_url(getattr(response, "url", url) or url)
        except Exception:
            return {"status": "rejected", "url": url, "reason": "redirect_out_of_scope",
                    "http_status": response.status_code, "final_url": getattr(response, "url", url),
                    "fetched_at": fetched_at, "content_type": response.headers.get("content-type", ""),
                    "last_known_good_retained": bool(previous)}
        content = response.content
        content_hash = hashlib.sha256(content).hexdigest()
        raw_path = None
        if raw_dir is not None:
            raw_root = Path(raw_dir)
            raw_root.mkdir(parents=True, exist_ok=True)
            suffix = ".pdf" if "pdf" in response.headers.get("content-type", "").lower() else ".body"
            raw_target = raw_root / f"{doc_id}{suffix}"
            raw_temp = raw_target.with_name(raw_target.name + f".{os.getpid()}.tmp")
            try:
                raw_temp.write_bytes(content)
                os.replace(raw_temp, raw_target)
            finally:
                try:
                    raw_temp.unlink()
                except FileNotFoundError:
                    pass
            raw_path = str(raw_target)
        if (previous and previous_extraction_verified
                and previous.get("source_sha256") == content_hash):
            refreshed = dict(previous)
            refreshed.update({
                "status_code": response.status_code,
                "last_checked_at": fetched_at,
                "etag": response.headers.get("ETag"),
                "last_modified": response.headers.get("Last-Modified"),
                "final_url": getattr(response, "url", url),
                "content_type": response.headers.get("content-type", "").lower(),
            })
            _atomic_json(output_path, refreshed)
            return {"status": "cached", "url": url, "reason": "content_unchanged",
                    "http_status": response.status_code, "final_url": getattr(response, "url", url),
                    "fetched_at": fetched_at, "content_type": response.headers.get("content-type", ""),
                    "content_sha256": content_hash, "raw_path": raw_path}
        content_type = response.headers.get("content-type", "").lower()
        path = urlparse(url).path.lower()
        if "pdf" in content_type or path.endswith(".pdf"):
            text = extract_pdf(content)
            title = Path(urlparse(url).path).name
        elif "html" in content_type or "xhtml" in content_type:
            soup = BeautifulSoup(response.text, "html.parser")
            title = soup.title.get_text(" ", strip=True) if soup.title else url
            for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header"]):
                tag.decompose()
            main = soup.find("main") or soup.find("article") or soup.body or soup
            text = "\n".join(main.stripped_strings)
        else:
            return {"status": "skipped", "url": url, "reason": f"Unsupported content type: {content_type}",
                    "http_status": response.status_code, "final_url": getattr(response, "url", url),
                    "fetched_at": fetched_at, "content_type": content_type,
                    "content_sha256": content_hash, "raw_path": raw_path}
        text = text.strip()
        if not text:
            return {"status": "empty", "url": url,
                    "reason": "extraction_empty; prior cache retained",
                    "http_status": response.status_code,
                    "final_url": getattr(response, "url", url),
                    "fetched_at": fetched_at, "content_type": content_type,
                    "content_sha256": content_hash, "raw_path": raw_path}
        record = {
            "doc_id": doc_id, "url": url, "title": title, "text": text,
            "content_type": content_type, "status_code": response.status_code,
            "collected_at": fetched_at,
            "last_checked_at": fetched_at,
            "verification_status": (previous or {}).get("verification_status", "NEEDS_VERIFICATION"),
            "etag": response.headers.get("ETag"),
            "last_modified": response.headers.get("Last-Modified"),
            "source_sha256": content_hash,
            "extraction_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "final_url": getattr(response, "url", url),
        }
        _atomic_json(output_path, record)
        return {"status": "success", "url": url, "characters": len(text),
                "http_status": response.status_code, "final_url": getattr(response, "url", url),
                "fetched_at": fetched_at, "content_type": content_type,
                "content_sha256": content_hash, "raw_path": raw_path}
    except Exception as exc:
        return {"status": "failed", "url": url, "error_type": type(exc).__name__, "last_known_good_retained": bool(previous)}
    finally:
        if session is None:
            client.close()


def load_inventory(path: str | Path, processed_dir: str | Path) -> tuple[set[str], bool]:
    """Return active URLs and whether an explicit inventory already existed.

    On a legacy install, all parseable cached URLs are seeded into the inventory
    so the first run cannot silently remove a source merely because it was not
    rediscovered.
    """
    inventory_path = Path(path)
    try:
        raw = json.loads(inventory_path.read_text(encoding="utf-8"))
        urls = raw.get("active_urls") if isinstance(raw, dict) else None
        if isinstance(urls, list) and all(isinstance(url, str) for url in urls):
            return set(urls), True
    except (OSError, json.JSONDecodeError):
        pass
    cached: set[str] = set()
    for file in Path(processed_dir).glob("*.json"):
        record = _read_cache(file)
        if record and isinstance(record.get("url"), str):
            cached.add(record["url"])
    return cached, False


def write_inventory(path: str | Path, urls: set[str], *, discovery_complete: bool) -> None:
    _atomic_json(Path(path), {
        "version": 1, "active_urls": sorted(urls),
        "discovery_complete": discovery_complete,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })


def backup_inventory(path: str | Path) -> tuple[bool, str | None]:
    target = Path(path)
    if not target.is_file():
        return False, None
    descriptor, name = tempfile.mkstemp(prefix=".fast_inventory_backup_", suffix=".json", dir=target.parent)
    os.close(descriptor)
    try:
        shutil.copyfile(target, name)
    except Exception:
        Path(name).unlink(missing_ok=True)
        raise
    return True, name


def restore_inventory(path: str | Path, *, existed: bool, backup_path: str | Path | None = None) -> None:
    """Restore active membership after a failed local/R2 activation."""
    target = Path(path)
    if existed:
        if backup_path is None or not Path(backup_path).is_file():
            raise OSError("The active-source inventory backup is unavailable.")
        os.replace(backup_path, target)
    else:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        if backup_path:
            try:
                Path(backup_path).unlink()
            except FileNotFoundError:
                pass


def cleanup_inventory_backup(path: str | Path | None) -> None:
    if path:
        try:
            Path(path).unlink()
        except OSError:
            pass


def run_ingestion(*, start_url: str = BASE_URL, max_pages: int = MAX_URLS,
                  raw_dir: str | Path = RAW, processed_dir: str | Path = PROCESSED,
                  index_dir: str | Path | None = None, reports_dir: str | Path = REPORTS,
                  inventory_path: str | Path = INVENTORY,
                  session_factory: Callable = make_session, max_workers: int = MAX_WORKERS,
                  build: bool = True, sleep_seconds: float = 0,
                  defer_inventory_backup_cleanup: bool = False,
                  acquire_lock: bool = True,
                  hold_activation_lock: bool = True,
                  registry_sync: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    """Reusable isolated runner; no directories are created until this call."""
    ensure_ingestion_enabled()
    from ingestion.build_fast_index import build_index
    from ingestion.runner_lock import ingestion_lock

    raw_dir, processed_dir, reports_dir = map(Path, (raw_dir, processed_dir, reports_dir))
    index_dir = Path(index_dir) if index_dir is not None else ROOT / "data" / "index_fast"
    raw_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)
    with ExitStack() as lock_context:
        if acquire_lock:
            lock_context.enter_context(ingestion_lock(Path(inventory_path).parent / ".fast_ingestion.lock"))
        if build and hold_activation_lock:
            lock_context.enter_context(ingestion_lock(Path(inventory_path).parent / ".fast_index_activation.lock"))
        discovery = discover_urls(start_url, max_pages=max_pages, session_factory=session_factory,
                                  sleep_seconds=sleep_seconds)
        prior, had_inventory = load_inventory(inventory_path, processed_dir)
        discovered = set(discovery.found_urls)
        # Only complete discovery can confirm removals. First inventory is
        # deliberately conservative and carries historical cache URLs forward.
        active = discovered if discovery.complete and had_inventory else prior | discovered
        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
            futures = {pool.submit(download_document, url, processed_dir=processed_dir,
                                   session_factory=session_factory): url for url in discovery.found_urls}
            for future in as_completed(futures):
                results.append(future.result())
        # Registry updates are recorded before index publication. A registry failure
        # therefore prevents this run from publishing a new index.
        registry_report = None
        if registry_sync is not None:
            by_url = {item.get("url"): item for item in results}
            observations = []
            for url in sorted(discovered):
                cached = _read_cache(processed_dir / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:18]}.json") or {}
                result = by_url.get(url, {})
                observations.append({
                    "url": url,
                    "title": cached.get("title", ""),
                    "content_hash": cached.get("source_sha256"),
                    "success": result.get("status") in {"success", "cached"},
                })
            registry_report = registry_sync(
                observations,
                active_urls=active if discovery.complete and had_inventory else None,
            )
        report: dict[str, Any] = {
            "status": "collected", "discovery": discovery.as_dict(),
            "active_sources_before": len(prior), "active_sources_candidate": len(active),
            "inventory_existed_before": had_inventory,
            "discovered_urls": len(discovered), "download_results": results,
            "cache_preserved_failures": sum(bool(item.get("last_known_good_retained")) for item in results),
            "removed_sources": sorted(prior - active) if discovery.complete and had_inventory else [],
            "legacy_inventory_seeded": not had_inventory,
        }
        if registry_report is not None:
            report["source_registry"] = registry_report
        if build:
            source_bindings = (registry_report or {}).get("source_bindings", {})
            report.update(build_index(processed_dir, index_dir, reports_dir, active_urls=active,
                                       registry_sources=source_bindings))
            backup_path = None
            existed = had_inventory
            inventory_written = False
            report["inventory_changed"] = False
            try:
                existed, backup_path = backup_inventory(inventory_path)
                report["inventory_existed_before"] = existed
                report["inventory_backup_path"] = backup_path
                write_inventory(inventory_path, active, discovery_complete=discovery.complete)
                inventory_written = True
                report["inventory_changed"] = True
            except Exception:
                from ingestion.index_publisher import rollback_index
                rollback_error = None
                try:
                    if report.get("backup"):
                        rollback_index(index_dir, report["backup"])
                    else:
                        live = index_dir / "chunks.jsonl"
                        if live.is_file() and report.get("sha256"):
                            from ingestion.index_publisher import sha256_of
                            if sha256_of(live) == report["sha256"]:
                                live.unlink()
                    if inventory_written and existed:
                        restore_inventory(inventory_path, existed=True, backup_path=backup_path)
                        backup_path = None
                    elif inventory_written:
                        restore_inventory(inventory_path, existed=False)
                except Exception as exc:
                    rollback_error = exc
                finally:
                    if rollback_error is None:
                        cleanup_inventory_backup(backup_path)
                if rollback_error is not None:
                    report["inventory_existed_before"] = existed
                    report["inventory_backup_path"] = backup_path
                    report["inventory_changed"] = inventory_written
                    raise FastIngestionActivationError(
                        "The published index could not be safely rolled back after inventory failure.", report
                    ) from rollback_error
                raise
            if not defer_inventory_backup_cleanup:
                cleanup_inventory_backup(backup_path)
        return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect SVCE pages and safely build data/index_fast.")
    parser.add_argument("--build-index", action="store_true")
    parser.add_argument("--start-url", default=BASE_URL)
    parser.add_argument("--max-pages", type=int, default=MAX_URLS)
    args = parser.parse_args(argv)
    if args.build_index and os.getenv("STIF_STORAGE_BACKEND", "local").strip().lower() in {"r2", "s3"}:
        raise RuntimeError("The fast CLI cannot activate an R2 generation; use the admin API in R2 mode.")
    report = run_ingestion(start_url=args.start_url, max_pages=args.max_pages, build=args.build_index)
    print(json.dumps({key: value for key, value in report.items() if key != "download_results"}, indent=2))


if __name__ == "__main__":
    main()
