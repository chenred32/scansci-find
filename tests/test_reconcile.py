import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scansci_find.cli import main
from scansci_find.reconcile import reconcile


def _candidate(doi="10.1000/x", arxiv_id=""):
    return {
        "title": "Paper",
        "authors": ["Ada Li"],
        "year": 2024,
        "doi": doi,
        "arxiv_id": arxiv_id,
        "journal": "Journal",
        "source_hits": ["OpenAlex"],
        "relevance_score": 0.5,
        "links": {},
        "access": {"fulltext_hint": "unknown", "requires_login": False, "requires_institution": False},
    }


def _entry(identifier, doi, success, error_type="", reason="", source=""):
    return {
        "identifier": identifier,
        "doi": doi,
        "success": success,
        "source": source,
        "file": "p.pdf" if success else "",
        "cached": False,
        "preprint_fallback": "",
        "error_type": error_type,
        "reason": reason,
    }


def _write_runs(tmp: Path, candidates, entries):
    (tmp / "candidates.json").write_text(json.dumps(candidates, ensure_ascii=False), encoding="utf-8")
    (tmp / "download_results.json").write_text(
        json.dumps({"service": "scansci-pdf", "entries": entries}, ensure_ascii=False), encoding="utf-8"
    )
    (tmp / "protocol.json").write_text(json.dumps({"query": "heat mapping"}), encoding="utf-8")


class ReconcileTests(unittest.TestCase):
    def test_legacy_manifest_in_pdfs_and_unclassified_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            _write_runs(out, [_candidate(), _candidate("10.1000/y")], [])
            (out / "download_results.json").unlink()
            (out / "pdfs").mkdir()
            entries = [
                {"identifier": "https://doi.org/10.1000/X", "source": "oa_manifest", "success": True},
                {"doi": "10.1000/y", "error": "timeout", "success": False},
            ]
            (out / "pdfs/download_results.json").write_text(json.dumps({"results": entries}), encoding="utf-8")
            report = reconcile(out)
            self.assertEqual(report["updated"], 2)
            self.assertEqual(report["status_counts"], {"downloaded": 1, "unknown": 1})
            self.assertEqual(report["results_file"], str(out / "pdfs/download_results.json"))
            rows = [json.loads(line) for line in (out / "candidates.jsonl").read_text("utf-8").splitlines()]
            self.assertEqual(rows[0]["access"]["download_source"], "oa_manifest")
            self.assertTrue(rows[1]["access"]["download_checked"])

    def test_ambiguous_reports_require_explicit_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            _write_runs(out, [_candidate()], [_entry("10.1000/x", "", False, "paywall")])
            (out / "pdfs").mkdir()
            chosen = out / "pdfs/download_results.json"
            chosen.write_text(json.dumps([_entry("10.1000/x", "", True)]), encoding="utf-8")
            before = (out / "candidates.json").read_bytes()
            with redirect_stdout(io.StringIO()) as output:
                self.assertNotEqual(main(["reconcile", directory]), 0)
                self.assertIn("--results", output.getvalue())
            self.assertEqual(before, (out / "candidates.json").read_bytes())
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["reconcile", directory, "--results", str(chosen)]), 0)
                self.assertEqual(json.loads(output.getvalue())["downloaded"], 1)

    def test_dual_format_uses_entries_once_and_skips_empty_identifiers(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            _write_runs(out, [_candidate(""), _candidate("", "2401.00001")], [])
            rows = [_entry("", "", True), _entry("https://arxiv.org/pdf/2401.00001v2.pdf", "", True)]
            payload = {"entries": rows, "results": rows}
            (out / "download_results.json").write_text(json.dumps(payload), encoding="utf-8")
            report = reconcile(out)
            self.assertEqual(report["results_entries"], 2)
            self.assertEqual(report["updated"], 1)
            restored = json.loads((out / "candidates.json").read_text("utf-8"))
            self.assertNotIn("download_checked", restored[0]["access"])
            self.assertEqual(restored[1]["access"]["access_status"], "downloaded")

    def test_retries_prefer_success_and_do_not_change_unmatched_candidates(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            other = _candidate("10.1000/unmatched")
            rows = [
                _entry("10.1000/x", "", True, source="oa_manifest"),
                _entry("doi:10.1000/X", "", False, "paywall"),
            ]
            _write_runs(out, [_candidate(), other], rows)
            report = reconcile(out)
            self.assertEqual(report["downloaded"], 1)
            restored = json.loads((out / "candidates.json").read_text("utf-8"))
            self.assertEqual(restored[1], other)
            self.assertEqual(restored[0]["access"]["download_source"], "oa_manifest")

    def test_bad_inputs_do_not_replace_candidate_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            _write_runs(out, [_candidate()], [_entry("10.1000/x", "", True)])
            candidates = out / "candidates.json"
            target = out / "candidates.jsonl"
            target.write_text("keep", encoding="utf-8")
            before = candidates.read_bytes()
            custom = out / "other.json"
            for invalid in ("{", "{}", '{"results":[null]}', '[{"success":"false"}]'):
                custom.write_text(invalid, encoding="utf-8")
                self.assertIn("error", reconcile(out, results_file=custom))
                self.assertEqual(candidates.read_bytes(), before)
            candidates.write_text("{", encoding="utf-8")
            self.assertIn("error", reconcile(out))
            candidates.unlink()
            self.assertIn("error", reconcile(out))
            self.assertFalse(candidates.exists())
            self.assertEqual(target.read_text("utf-8"), "keep")

    def test_success_writes_downloaded_status_and_source(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            candidates = [_candidate(doi="10.1000/x")]
            _write_runs(tmp, candidates, [_entry("10.1000/x", "10.1000/x", True, source="Sci-Hub(se)")])

            report = reconcile(tmp)

            self.assertEqual(report["updated"], 1)
            self.assertEqual(report["status_counts"], {"downloaded": 1})
            candidate = json.loads((tmp / "candidates.json").read_text(encoding="utf-8"))[0]
            self.assertEqual(candidate["access"]["access_status"], "downloaded")
            self.assertEqual(candidate["access"]["download_source"], "Sci-Hub(se)")
            self.assertTrue(candidate["access"]["download_checked"])
            self.assertTrue((tmp / "reconcile_report.json").exists())
            self.assertTrue((tmp / "evidence_table.csv").exists())

    def test_paywall_failure_maps_to_needs_institution(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            candidates = [_candidate(doi="10.1000/x")]
            _write_runs(tmp, candidates, [_entry("10.1000/x", "10.1000/x", False, error_type="paywall")])

            reconcile(tmp)

            candidate = json.loads((tmp / "candidates.json").read_text(encoding="utf-8"))[0]
            self.assertEqual(candidate["access"]["access_status"], "needs_institution")

    def test_cloudflare_failure_maps_to_anti_bot_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            candidates = [_candidate(doi="10.1000/x")]
            _write_runs(tmp, candidates, [_entry("10.1000/x", "10.1000/x", False, error_type="cloudflare_blocked")])

            reconcile(tmp)

            candidate = json.loads((tmp / "candidates.json").read_text(encoding="utf-8"))[0]
            self.assertEqual(candidate["access"]["access_status"], "anti_bot_blocked")

    def test_suspicious_pdf_maps_to_html_not_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            candidates = [_candidate(doi="10.1000/x")]
            _write_runs(tmp, candidates, [_entry("10.1000/x", "10.1000/x", False, error_type="suspicious_pdf")])

            reconcile(tmp)

            candidate = json.loads((tmp / "candidates.json").read_text(encoding="utf-8"))[0]
            self.assertEqual(candidate["access"]["access_status"], "html_not_pdf")

    def test_arxiv_candidates_match_by_arxiv_id(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            candidates = [_candidate(doi="", arxiv_id="2401.00001")]
            _write_runs(tmp, candidates, [_entry("2401.00001", "", True, source="arXiv")])

            report = reconcile(tmp)

            self.assertEqual(report["updated"], 1)

    def test_unmatched_candidates_are_left_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            candidates = [_candidate(doi="10.1000/x")]
            _write_runs(tmp, candidates, [_entry("10.9999/other", "10.9999/other", True)])

            report = reconcile(tmp)

            self.assertEqual(report["updated"], 0)
            candidate = json.loads((tmp / "candidates.json").read_text(encoding="utf-8"))[0]
            self.assertNotIn("download_checked", candidate["access"])

    def test_evidence_dimensions_are_recomputed(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            candidates = [_candidate(doi="10.1000/x")]
            _write_runs(tmp, candidates, [_entry("10.1000/x", "10.1000/x", True, source="OA")])

            reconcile(tmp)

            candidate = json.loads((tmp / "candidates.json").read_text(encoding="utf-8"))[0]
            self.assertEqual(candidate["evidence_dimensions"]["availability"]["status"], "downloaded")


if __name__ == "__main__":
    unittest.main()
