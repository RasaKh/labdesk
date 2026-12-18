import json
import io
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

import pandas as pd

from labdesk import (attempts, backup, config, datasets, db, evidence,
                      exports_v1, harvest, plots_run, projects, reporting,
                      revisions, workflow)
from labdesk.api import create_app
from labdesk.jobs import JOBS


class ArchitectureV1Case(unittest.TestCase):
    def setUp(self):
        self._orig = {
            "db_path": db.DB_PATH,
            "datasets_dir": datasets.DATA_DIR,
            "revisions_dir": revisions.DATA_DIR,
            "backup_dir": backup.BACKUP_DIR,
            "exports_v1_dir": exports_v1.EXPORT_DIR,
            "conf_path": config.CONF_PATH,
            "config": dict(config.CONFIG),
            "cfg_fig_dir": config.FIG_DIR,
            "cfg_export_dir": config.EXPORT_DIR,
            "cfg_backup_dir": config.BACKUP_DIR,
            "reporting_export_dir": reporting.EXPORT_DIR,
            "plots_fig_dir": plots_run.FIG_DIR,
        }
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.backups = self.root / "backups"
        self.exports = self.root / "exports"
        self.figs = self.root / "figures"
        self.backups.mkdir()
        self.exports.mkdir()
        self.figs.mkdir()
        db.close()
        db.DB_PATH = str(self.root / "labdesk.db")
        datasets.DATA_DIR = str(self.data)
        revisions.DATA_DIR = str(self.data)
        backup.BACKUP_DIR = str(self.backups)
        exports_v1.EXPORT_DIR = str(self.exports)
        config.CONF_PATH = str(self.root / "config.json")
        config.CONFIG.clear()
        config.CONFIG.update(config.DEFAULT_CONFIG)
        config.FIG_DIR = str(self.figs)
        config.EXPORT_DIR = str(self.exports)
        config.BACKUP_DIR = str(self.backups)
        reporting.EXPORT_DIR = str(self.exports)
        plots_run.FIG_DIR = str(self.figs)
        datasets._cache.clear()
        JOBS.cancel_all()
        JOBS.clear_finished()
        db.init()
        for pid in ("p1", "p2"):
            db.insert("project", {"id": pid, "name": pid, "kind": "analysis",
                                  "question": "q", "created_at": time.time(),
                                  "updated_at": time.time(), "revision": 1})

    def tearDown(self):
        deadline = time.time() + 3
        while any(j.status in ("queued", "running") for j in JOBS.jobs.values()) and time.time() < deadline:
            time.sleep(.02)
        db.close()
        datasets._cache.clear()
        db.DB_PATH = self._orig["db_path"]
        datasets.DATA_DIR = self._orig["datasets_dir"]
        revisions.DATA_DIR = self._orig["revisions_dir"]
        backup.BACKUP_DIR = self._orig["backup_dir"]
        exports_v1.EXPORT_DIR = self._orig["exports_v1_dir"]
        config.CONF_PATH = self._orig["conf_path"]
        config.CONFIG.clear()
        config.CONFIG.update(self._orig["config"])
        config.FIG_DIR = self._orig["cfg_fig_dir"]
        config.EXPORT_DIR = self._orig["cfg_export_dir"]
        config.BACKUP_DIR = self._orig["cfg_backup_dir"]
        reporting.EXPORT_DIR = self._orig["reporting_export_dir"]
        plots_run.FIG_DIR = self._orig["plots_fig_dir"]
        self.tmp.cleanup()

    def make_dataset(self, pid="p1"):
        path = self.root / f"{pid}.csv"
        pd.DataFrame({"x": [1.0, 2.0, 3.0, 4.0],
                      "group": ["a", "a", "b", "b"]}).to_csv(path, index=False)
        return datasets.import_file(str(path), project_id=pid)

    def test_numbered_migrations_are_recorded(self):
        rows = db.query("SELECT version,name,checksum FROM schema_migration ORDER BY version")
        self.assertEqual([1, 2, 3, 4, 5, 6], [r["version"] for r in rows])
        self.assertTrue(all(len(r["checksum"]) == 64 for r in rows))
        db.init()
        self.assertEqual(6, db.one("SELECT COUNT(*) c FROM schema_migration")["c"])

    def test_dataset_versions_and_dictionary_revisions_are_immutable(self):
        did = self.make_dataset()
        baseline = revisions.current("p1", did)
        old = datasets.read_any(baseline["path"])
        derived = revisions.transform("p1", did, baseline["id"], {
            "kind": "derive_transform", "source": "x", "target": "x_log",
            "transform": "log", "parameters": {},
        })
        self.assertNotEqual(baseline["id"], derived["id"])
        self.assertEqual(["x", "group"], list(old.columns))
        self.assertEqual(["x", "group", "x_log"], list(datasets.read_any(derived["path"]).columns))
        self.assertTrue(os.path.exists(baseline["path"]))
        first = revisions.dictionary("p1", did)
        payload = first["payload"]
        for value in payload.values():
            value["reviewed"] = True
        second = revisions.create_dictionary("p1", did, payload,
                                             expected_revision=first["revision"])
        self.assertTrue(second["reviewed"])
        with self.assertRaisesRegex(RuntimeError, "changed"):
            revisions.create_dictionary("p1", did, payload,
                                        expected_revision=first["revision"])

    def test_scoped_v1_preview_does_not_leak_dataset(self):
        did = self.make_dataset("p1")
        version = revisions.current("p1", did)
        app = create_app()
        app.testing = True
        client = app.test_client()
        good = client.get(f"/api/v1/projects/p1/datasets/{did}/versions/{version['id']}/preview")
        self.assertEqual(200, good.status_code)
        self.assertEqual(4, good.get_json()["total"])
        other = client.get(f"/api/v1/projects/p2/datasets/{did}/versions/{version['id']}/preview")
        self.assertEqual(404, other.status_code)
        self.assertNotIn("rows", other.get_json())

    def test_preflight_is_version_bound_and_submission_is_idempotent(self):
        did = self.make_dataset()
        pf = attempts.preflight("p1", {"test": "describe", "dataset": did,
                                       "roles": {"vars": ["x"]},
                                       "params": {"normality": False}})
        submitted = attempts.submit("p1", {"preflight_token": pf["preflight_token"]},
                                    idempotency_key="same-request")
        again = attempts.submit("p1", {"preflight_token": pf["preflight_token"]},
                                idempotency_key="same-request")
        self.assertEqual(submitted["id"], again["id"])
        deadline = time.time() + 4
        row = submitted
        while row["status"] in ("queued", "running") and time.time() < deadline:
            time.sleep(.02)
            row = attempts.detail("p1", submitted["id"])
        self.assertEqual("succeeded", row["status"])
        self.assertIsNotNone(row["run_id"])
        stored_job = db.one("SELECT * FROM job WHERE id=?", (row["job_id"],))
        self.assertEqual("done", stored_job["status"])
        self.assertIsNotNone(stored_job["result"])

    def test_attempt_is_never_terminal_before_its_job(self):
        # Regression: the attempt used to be marked succeeded inside the job
        # body, so a poller could see a finished attempt with a running job.
        did = self.make_dataset()
        for i in range(10):
            pf = attempts.preflight("p1", {"test": "describe", "dataset": did,
                                           "roles": {"vars": ["x"]},
                                           "params": {"normality": False}})
            row = attempts.submit("p1", {"preflight_token": pf["preflight_token"]})
            deadline = time.time() + 4
            while time.time() < deadline:
                row = attempts.detail("p1", row["id"])
                if row["status"] not in ("queued", "running"):
                    job = db.one("SELECT status FROM job WHERE id=?", (row["job_id"],))
                    self.assertEqual("done", job["status"], f"iteration {i}")
                    break
                time.sleep(.001)
            self.assertEqual("succeeded", row["status"])

    def test_attempt_cancelled_before_start_is_settled(self):
        did = self.make_dataset()
        pf = attempts.preflight("p1", {"test": "describe", "dataset": did,
                                       "roles": {"vars": ["x"]},
                                       "params": {"normality": False}})
        gate = threading.Event()
        blockers = [JOBS.submit("test", "hold worker", lambda ctl: gate.wait(3))
                    for _ in range(max(1, int(config.get("max_concurrent_jobs", 2))))]
        try:
            row = attempts.submit("p1", {"preflight_token": pf["preflight_token"]})
            JOBS.get(row["job_id"]).cancel()
        finally:
            gate.set()
        deadline = time.time() + 4
        while row["status"] in ("queued", "running") and time.time() < deadline:
            time.sleep(.02)
            row = attempts.detail("p1", row["id"])
        self.assertEqual("cancelled", row["status"])
        self.assertIsNotNone(row["ended_at"])
        self.assertTrue(all(b.status == "done" for b in blockers))

    def test_path_import_refuses_proxied_requests(self):
        app = create_app()
        app.testing = True
        client = app.test_client()
        missing = str(self.root / "missing.csv")
        direct = client.post("/api/datasets/path", json={"path": missing})
        self.assertEqual(400, direct.status_code)  # passed the guard, no file
        for header in ("X-Forwarded-For", "X-Real-IP", "Forwarded", "CF-Connecting-IP"):
            proxied = client.post("/api/datasets/path", json={"path": missing},
                                  headers={header: "203.0.113.7"})
            self.assertEqual(403, proxied.status_code, header)

    def test_changed_execution_defaults_invalidate_preflight(self):
        did = self.make_dataset()
        pf = attempts.preflight("p1", {"test": "describe", "dataset": did,
                                       "roles": {"vars": ["x"]},
                                       "params": {"normality": False}})
        old = config.CONFIG["alpha"]
        try:
            config.CONFIG["alpha"] = 0.01
            with self.assertRaisesRegex(attempts.Conflict, "defaults changed"):
                attempts.submit("p1", {"preflight_token": pf["preflight_token"]})
        finally:
            config.CONFIG["alpha"] = old

    def test_api_config_never_returns_secret(self):
        app = create_app()
        app.testing = True
        client = app.test_client()
        old = config.CONFIG.get("ncbi_api_key", "")
        try:
            response = client.post("/api/config", json={"ncbi_api_key": "secret-value"})
            self.assertEqual(200, response.status_code)
            self.assertEqual("", response.get_json()["ncbi_api_key"])
            self.assertEqual("secret-value", config.CONFIG["ncbi_api_key"])
        finally:
            config.CONFIG["ncbi_api_key"] = old

    def test_v1_import_preserves_original_upload(self):
        app = create_app()
        app.testing = True
        client = app.test_client()
        response = client.post("/api/v1/projects/p1/imports", data={
            "file": (io.BytesIO(b"subject_id,value\n001,3\n002,-\n"), "source.csv")
        }, content_type="multipart/form-data")
        self.assertEqual(201, response.status_code, response.get_json())
        did = response.get_json()["dataset"]["id"]
        source = db.one("SELECT * FROM dataset_source WHERE dataset_id=?", (did,))
        artifact = db.one("SELECT * FROM artifact WHERE id=?", (source["artifact_id"],))
        self.assertEqual(b"subject_id,value\n001,3\n002,-\n", Path(artifact["path"]).read_bytes())
        self.assertEqual(["001", "002"], datasets.load(did)["subject_id"].tolist())
        # '-' is preserved unless an import plan explicitly calls it missing.
        self.assertEqual("-", str(datasets.load(did)["value"].iloc[1]))

    def test_drafts_families_and_reports_are_revisioned_and_scoped(self):
        first = workflow.save_draft("p1", "primary", {"test": "describe"})
        with self.assertRaises(workflow.RevisionConflict):
            workflow.save_draft("p1", "primary", {"test": "ttest_ind"}, 0)
        second = workflow.save_draft("p1", "primary", {"test": "ttest_ind"},
                                     first["revision"])
        self.assertEqual(2, second["revision"])
        family1 = workflow.create_family("p1", "primary outcomes", .05, "holm",
                                         [{"hypothesis": "H1"}], True)
        family2 = workflow.create_family("p1", "primary outcomes", .05, "holm",
                                         [{"hypothesis": "H1"}, {"hypothesis": "H2"}], True)
        self.assertEqual(1, family1["revision"])
        self.assertEqual(2, family2["revision"])
        db.log_run(id="run1", project_id="p1", dataset_sha="x",
                   test_id="describe", status="ok", result={})
        report = workflow.create_report_snapshot("p1", "Results", {"run_ids": ["run1"]})
        self.assertEqual(["run1"], report["selection"]["run_ids"])
        with self.assertRaisesRegex(ValueError, "inaccessible"):
            workflow.create_report_snapshot("p2", "Leak", {"run_ids": ["run1"]})

    def test_backup_and_audit_export_have_verified_manifests(self):
        self.make_dataset()
        exported = exports_v1.create_audit_bundle("p1", include_data=True)
        self.assertTrue(Path(exported["path"]).is_file())
        self.assertEqual("record_only", exported["reproducibility_status"])
        made = backup.create()
        self.assertTrue(made["verified"])
        checked = backup.verify(made["path"])
        self.assertTrue(checked["ok"], checked["errors"])
        restored = backup.restore(made["path"], str(self.root / "restored"))
        self.assertTrue(restored["verified"])
        self.assertTrue(Path(restored["database"]).is_file())
        restored_db = db.sqlite3.connect(restored["database"])
        try:
            artifact = restored_db.execute("SELECT path FROM artifact LIMIT 1").fetchone()
            self.assertIsNotNone(artifact)
            self.assertTrue(Path(artifact[0]).is_file())
        finally:
            restored_db.close()

    def test_project_updates_use_optimistic_revision(self):
        p = projects.get("p1")
        changed = projects.update("p1", {"question": "new"}, p["revision"])
        self.assertEqual(p["revision"] + 1, changed["revision"])
        with self.assertRaisesRegex(RuntimeError, "changed"):
            projects.update("p1", {"question": "stale"}, p["revision"])

    def test_harvest_retains_every_hit_and_separates_reports(self):
        original = harvest.CLIENTS.get("pubmed")
        harvest.CLIENTS["pubmed"] = lambda params, ctl: {"records": [
            {"source": "pubmed", "source_uid": "1", "doi": "10.1/example",
             "title": "Trial report", "fetched_at": time.time()},
            {"source": "pubmed", "source_uid": "2", "doi": "10.1/example",
             "title": "Trial report duplicate", "fetched_at": time.time()},
        ]}
        try:
            result = harvest.harvest("pubmed", {"query": "trial"}, "p1")
        finally:
            harvest.CLIENTS["pubmed"] = original
        self.assertEqual(1, result["stored"])
        self.assertEqual(1, result["duplicates_skipped"])
        self.assertEqual(2, db.one("SELECT COUNT(*) c FROM retrieval_hit WHERE project_id='p1'")["c"])
        self.assertEqual(1, db.one("SELECT COUNT(*) c FROM evidence_report WHERE project_id='p1'")["c"])
        search = db.one("SELECT * FROM search_execution WHERE id=?",
                        (result["search_execution_id"],))
        self.assertEqual("completed", search["status"])

        record = db.one("SELECT id FROM record WHERE project_id='p1' AND dedup_of IS NULL")
        report = evidence.ensure_report("p1", record["id"])
        study = evidence.create_study("p1", "Example trial", [report["id"]])
        self.assertEqual(report["id"], study["reports"][0]["id"])
        with self.assertRaisesRegex(ValueError, "belong"):
            evidence.create_study("p2", "Cross-project leak", [report["id"]])

        app = create_app()
        app.testing = True
        client = app.test_client()
        executions = client.get("/api/v1/projects/p1/search-executions")
        self.assertEqual(200, executions.status_code)
        hits = client.get(f"/api/v1/projects/p1/search-executions/{search['id']}/hits")
        self.assertEqual(2, len(hits.get_json()["items"]))
        listed = client.get("/api/v1/projects/p1/studies")
        self.assertEqual(study["id"], listed.get_json()["items"][0]["id"])

    def test_record_filter_semantics_and_multitab_scoping(self):
        db.insert("record", {"id": "r_human", "project_id": "p1", "title": "Human cell trial", "abstract": ""})
        db.insert("record", {"id": "r_rat", "project_id": "p1", "title": "Rat spinal study", "abstract": ""})
        db.insert("record", {"id": "r_murine", "project_id": "p1", "title": "Mouse model", "abstract": "murine assay"})
        db.insert("record", {"id": "r_p2", "project_id": "p2", "title": "Other project rat", "abstract": ""})
        config.update({"active_project": "p2"})

        app = create_app()
        app.testing = True
        client = app.test_client()

        # query ("Keep only records matching") previews & deletes non-matching records in ?project=p1
        prev = client.post("/api/records/preview?project=p1", json={"query": "Human OR murine"}).get_json()
        self.assertEqual(1, prev["matched"])
        self.assertEqual(3, prev["total"])
        self.assertEqual("Rat spinal study", prev["sample"][0]["title"])

        # not_query ("Remove records matching") deletes records matching any OR-separated term
        rm = client.post("/api/records/delete?project=p1", json={"not_query": "Rat OR murine"}).get_json()
        self.assertEqual(2, rm["deleted"])
        left_p1 = [r["id"] for r in db.query("SELECT id FROM record WHERE project_id='p1'")]
        self.assertEqual(["r_human"], left_p1)
        # p2 untouched despite active_project == "p2"
        self.assertIsNotNone(db.one("SELECT id FROM record WHERE id='r_p2'"))

    def test_record_and_project_deletes_succeed_with_retrieval_hits(self):
        original = harvest.CLIENTS.get("pubmed")
        harvest.CLIENTS["pubmed"] = lambda params, ctl: {"records": [
            {"source": "pubmed", "source_uid": "10", "doi": "10.1/a", "title": "Paper A", "fetched_at": time.time()},
            {"source": "pubmed", "source_uid": "11", "doi": "10.1/b", "title": "Paper B", "fetched_at": time.time()},
            {"source": "pubmed", "source_uid": "12", "doi": "10.1/c", "title": "Paper C", "fetched_at": time.time()},
        ]}
        try:
            harvest.harvest("pubmed", {"query": "spinal"}, "p1")
        finally:
            harvest.CLIENTS["pubmed"] = original

        recs = db.query("SELECT id FROM record WHERE project_id='p1' ORDER BY id")
        self.assertEqual(3, len(recs))
        app = create_app()
        app.testing = True
        client = app.test_client()

        # 1. Single record delete sets retrieval_hit.record_id to NULL instead of FK error
        r1 = client.delete(f"/api/records/{recs[0]['id']}?project=p1")
        self.assertEqual(200, r1.status_code)
        hit = db.one("SELECT record_id FROM retrieval_hit WHERE project_id='p1' AND record_id IS NULL")
        self.assertIsNotNone(hit)

        # 2. Bulk delete succeeds with retrieval_hit present
        r2 = client.post("/api/records/delete?project=p1", json={"ids": [recs[1]["id"]]})
        self.assertEqual(200, r2.status_code)
        self.assertEqual(1, r2.get_json()["deleted"])

        # 3. Reset corpus succeeds with retrieval_hit present
        r3 = client.post("/api/reset?project=p1", json={"scope": "corpus", "confirm": True})
        self.assertEqual(200, r3.status_code)
        self.assertEqual(0, db.one("SELECT COUNT(*) c FROM record WHERE project_id='p1'")["c"])

        # 4. Project purge deletes remaining search_execution/retrieval_hit, datasets, artifacts, bundles cleanly
        did = self.make_dataset("p1")
        exports_v1.create_audit_bundle("p1", include_data=True)
        r4 = client.delete("/api/projects/p1?purge=1")
        self.assertEqual(200, r4.status_code)
        self.assertIsNone(db.one("SELECT id FROM project WHERE id='p1'"))
        self.assertEqual(0, db.one("SELECT COUNT(*) c FROM retrieval_hit WHERE project_id='p1'")["c"])
        self.assertEqual(0, db.one("SELECT COUNT(*) c FROM export_bundle WHERE project_id='p1'")["c"])
        self.assertNotIn(did, datasets._cache)

    def test_v1_filter_rows_lazy_operators_and_422_on_type_mismatch(self):
        path = self.root / "str.csv"
        pd.DataFrame({"grp": ["a", None, "b"], "val": [1.0, 2.0, 3.0]}).to_csv(path, index=False)
        did = datasets.import_file(str(path), project_id="p1")
        base = revisions.current("p1", did)
        app = create_app()
        app.testing = True
        client = app.test_client()

        ok_missing = client.post(
            f"/api/v1/projects/p1/datasets/{did}/versions",
            json={"parent_id": base["id"], "operation": {"kind": "filter_rows", "column": "grp", "operator": "is_missing"}},
        )
        self.assertEqual(201, ok_missing.status_code, ok_missing.get_json())
        self.assertEqual(1, ok_missing.get_json()["n_rows"])

        ok_eq = client.post(
            f"/api/v1/projects/p1/datasets/{did}/versions",
            json={"parent_id": base["id"], "operation": {"kind": "filter_rows", "column": "grp", "operator": "eq", "value": "a"}},
        )
        self.assertEqual(201, ok_eq.status_code, ok_eq.get_json())
        self.assertEqual(1, ok_eq.get_json()["n_rows"])

        bad_lt = client.post(
            f"/api/v1/projects/p1/datasets/{did}/versions",
            json={"parent_id": base["id"], "operation": {"kind": "filter_rows", "column": "grp", "operator": "lt", "value": 5}},
        )
        self.assertEqual(422, bad_lt.status_code, bad_lt.get_json())

    def test_multitab_run_plot_download_scoping_and_payload_validation(self):
        did = self.make_dataset("p1")
        config.update({"active_project": "p2"})
        app = create_app()
        app.testing = True
        client = app.test_client()

        # Non-dict JSON body returns HTTP 400 rather than 500
        bad_body = client.post("/api/config", json=["bad"])
        self.assertEqual(400, bad_body.status_code)
        bad_alpha = client.post("/api/config", json={"alpha": 1.5})
        self.assertEqual(400, bad_alpha.status_code)

        # Multi-tab run as_job against ?project=p1 while active_project is p2
        run_resp = client.post(
            "/api/run?project=p1",
            json={"test": "describe", "dataset": did, "roles": {"vars": ["x"]}, "params": {"normality": False}, "as_job": True},
        )
        self.assertEqual(200, run_resp.status_code, run_resp.get_json())
        jid = run_resp.get_json()["job"]
        job_resp = client.get(f"/api/jobs/{jid}?project=p1")
        self.assertEqual(200, job_resp.status_code)
        self.assertEqual("p1", job_resp.get_json()["project_id"])
        deadline = time.time() + 4
        while time.time() < deadline:
            if client.get(f"/api/jobs/{jid}?project=p1").get_json()["status"] in ("done", "failed"):
                break
            time.sleep(.02)

        # Plot + URL-encoded /api/figure + /api/download cross-project 404
        plot_resp = client.post(
            "/api/plot?project=p1",
            json={"plot": "qq", "result": {"kind": "table"}, "spec": {"dataset": did, "roles": {"vars": ["x"]}}},
        )
        self.assertEqual(200, plot_resp.status_code, plot_resp.get_json())
        pdata = plot_resp.get_json()
        self.assertIn("project=p1", pdata["url"])
        self.assertIn("project=p1", pdata["download_url"])
        with client.get(pdata["url"]) as r_fig:
            self.assertEqual(200, r_fig.status_code)
        with client.get(pdata["download_url"]) as r_dl:
            self.assertEqual(200, r_dl.status_code)
        from urllib.parse import quote
        self.assertEqual(404, client.get(f"/api/figure?path={quote(pdata['path'], safe='')}&project=p2").status_code)
        self.assertEqual(404, client.get(f"/api/download?path={quote(pdata['path'], safe='')}&project=p2").status_code)

        # Bundle download cross-project 404
        b_resp = client.post("/api/report/bundle?project=p1", json={"dataset": did})
        self.assertEqual(200, b_resp.status_code, b_resp.get_json())
        bdata = b_resp.get_json()
        with client.get(bdata["download_url"]) as r_bdl:
            self.assertEqual(200, r_bdl.status_code)
        self.assertEqual(404, client.get(f"/api/download?path={quote(bdata['path'], safe='')}&project=p2").status_code)

    def test_backup_restore_rejects_zip_slip_artifact_id(self):
        import zipfile
        self.make_dataset("p1")
        made = backup.create()
        tampered = self.root / "tampered.zip"
        with zipfile.ZipFile(made["path"]) as src, zipfile.ZipFile(tampered, "w") as dst:
            manifest = json.loads(src.read("manifest.json"))
            for item in src.infolist():
                if item.filename != "manifest.json":
                    dst.writestr(item, src.read(item.filename))
            manifest["artifacts"][0]["id"] = "../evil"
            dst.writestr("manifest.json", json.dumps(manifest))

        checked = backup.verify(str(tampered))
        self.assertFalse(checked["ok"])
        with self.assertRaises(Exception):
            backup.restore(str(tampered), str(self.root / "restore_evil"))

    def test_workflow_corrections_dictionary_reviewed_and_sentence_bounds(self):
        for corr in ("fdr_bh", "fdr_by", "sidak", "storey"):
            fam = workflow.create_family("p1", f"fam_{corr}", 0.05, corr, [{"hypothesis": "H1"}])
            self.assertEqual(corr, fam["correction"])

        did = self.make_dataset("p1")
        ok_before, _ = projects._has_dictionary("p1")
        self.assertFalse(ok_before)
        d = datasets.meta(did)["dictionary"]
        d["x"]["reviewed"] = True
        datasets.set_dictionary(did, d)
        ok_after, _ = projects._has_dictionary("p1")
        self.assertTrue(ok_after)

        # Malformed comparison payloads should not raise IndexError
        txt = reporting.sentence({"kind": "comparison", "levels": ["only"], "mean": [1.0], "sd": [0.2], "diff_ci": [0.1], "p": 0.04})
        self.assertIsInstance(txt, str)


if __name__ == "__main__":
    unittest.main()
