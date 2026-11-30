"""One isolated corpus-sized smoke measurement; outputs exact local metrics."""

from __future__ import annotations

import json
import hashlib
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests._support import BM25_STUBBED
from ingestion.build_fast_index import build_index


class FastIngestionPerformanceTests(unittest.TestCase):
    def test_corpus_sized_synthetic_build_and_cold_retrieval(self):
        try:
            import psutil
        except ImportError:  # pragma: no cover - fallback for minimal environments
            psutil = None

        def sample_peak(action):
            if psutil is None:
                import tracemalloc
                tracemalloc.start()
                result = action()
                _current, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                return result, peak, "python allocations (tracemalloc fallback)"
            process = psutil.Process()
            baseline = process.memory_info().rss
            peak = [baseline]
            stop = threading.Event()

            def sample():
                while not stop.wait(0.025):
                    try:
                        peak[0] = max(peak[0], process.memory_info().rss)
                    except psutil.Error:
                        return

            worker = threading.Thread(target=sample, daemon=True)
            worker.start()
            try:
                result = action()
            finally:
                stop.set()
                worker.join()
            peak[0] = max(peak[0], process.memory_info().rss)
            return result, max(0, peak[0] - baseline), "sampled process RSS (25 ms)"

        count = 24_735
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, index_dir, reports = root / "processed", root / "index_fast", root / "reports"
            source.mkdir()
            remaining = count
            document = 0
            while remaining:
                chunks_for_document = min(25, remaining)
                blocks = []
                for segment in range(chunks_for_document):
                    marker = f" SVCE Tirupati document {document} segment {segment} "
                    blocks.append((marker + "x" * 1550)[:1550])
                tail = (f" SVCE Tirupati document {document} final segment " + "z" * 250)[:250]
                text = "".join(blocks) + tail
                (source / f"{document:05d}.json").write_text(json.dumps({
                    "doc_id": f"doc-{document:05d}", "url": f"https://svce.edu.in/synthetic/{document}",
                    "title": f"Synthetic SVCE page {document}", "text": text,
                    "extraction_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                }), encoding="utf-8")
                remaining -= chunks_for_document
                document += 1
            started = time.perf_counter()
            (report, build_peak_bytes, memory_method) = sample_peak(
                lambda: build_index(source, index_dir, reports)
            )
            build_seconds = time.perf_counter() - started
            from api import retrieval
            fast_path = index_dir / "chunks.jsonl"
            with (
                mock.patch.object(retrieval, "FAST_CHUNKS_PATH", fast_path),
                mock.patch.object(retrieval, "OLD_CHUNKS_PATH", root / "absent" / "chunks.jsonl"),
                mock.patch.object(retrieval, "ROOT", root),
            ):
                retrieval._reset_state_for_tests()
                started = time.perf_counter()
                status, retrieval_peak_bytes, _ = sample_peak(retrieval.reload_index)
                cold_start_seconds = time.perf_counter() - started
                self.assertEqual(status["chunks_loaded"], count)
                retrieval._reset_state_for_tests()
            baseline_size_path = root / "without-source-refs.jsonl"
            with fast_path.open("r", encoding="utf-8") as source_file, baseline_size_path.open("w", encoding="utf-8") as baseline_file:
                for line in source_file:
                    row = json.loads(line)
                    row.pop("source_refs", None)
                    baseline_file.write(json.dumps(row, ensure_ascii=False) + "\n")
            print("FAST_INGESTION_BENCHMARK=" + json.dumps({
                "synthetic_documents": document,
                "chunks": report["unique_chunks_written"],
                "build_seconds": round(build_seconds, 3),
                "cold_retrieval_load_seconds": round(cold_start_seconds, 3),
                "index_bytes": fast_path.stat().st_size,
                "index_bytes_without_provenance": baseline_size_path.stat().st_size,
                "build_peak_memory_delta_bytes": build_peak_bytes,
                "cold_load_peak_memory_delta_bytes": retrieval_peak_bytes,
                "memory_method": memory_method,
                "bm25_stubbed": BM25_STUBBED,
            }, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
