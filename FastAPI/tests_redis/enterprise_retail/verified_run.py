"""Opt-in single-case validation. Run with the FastAPI test interpreter. Never approve incomplete extractions."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import httpx


def main(
    case,
    *,
    live_model=False,
    browser=False,
    supplement=False,
    guided=False,
):
    if guided and (browser or supplement):
        raise ValueError("Guided delivery uses the original request only")
    root = Path.cwd()
    assert (root / "tests_redis/r3_support.py").is_file()
    sys.path[:0] = [str(root), str(root / "backend")]
    for name in ("DEEPSEEK_API_KEY", "NATIVE_TEST_RETAIL_DEEPSEEK"):
        os.environ.pop(name, None)
    os.environ.update(
        R3_P4_REPORTS="1",
        MYSQL_IMAGE="mysql:8.4@sha256:8c233bad33d520a7aae1c1e619c3a9775f4a1ba2d463d692fada04ec7f40be00",
        R3_AGENT_ROOT=str(root.parent / "agent"),
        R3_DEERFLOW_ROOT=str(root.parent / "DeerFlow"),
        DATAAGENT_ENV_FILE=".p5-synthetic",
        PROJECT_NAME="Enterprise verified analysis",
        SECRET_KEY=uuid4().hex + uuid4().hex,
        FIRST_SUPERUSER="retail@example.com",
        FIRST_SUPERUSER_PASSWORD=uuid4().hex,
        DATABASE_URL="mysql+pymysql://placeholder@127.0.0.1:1/placeholder",
    )

    os.environ.update(
        R3_BACKEND_IMAGE=os.getenv(
            "P7_BACKEND_IMAGE", "dataagent-plan-bundle-backend:local"
        ),
        R1_TEST_BACKEND_IMAGE=os.getenv(
            "P7_BACKEND_IMAGE", "dataagent-plan-bundle-backend:local"
        ),
        R3_WORKSPACE_CLI="1",
        R3_NATIVE_AIO_IMAGE=os.getenv("P7_AIO_IMAGE", "dataagent-context-stack:local"),
    )

    from tests_redis.r3_support import API, gateway, loopback_port, owner, stack, until
    from tests_redis.test_p5_reliability import CONFIG, journal_state, post, upload

    inputs = {
        "finance_policy.docx": "c071724e5eeb48b539746eaa08f8583c8c2d3990ffdb9586799803a05ea64d01",
        "inventory_daily.xlsx": "7f4ea7e046a4f3175fb06385767af611e1196ebcf7dc239de5cdc346998cc180",
        "management_revision.pdf": "bac803603b716b11bbb186a8ccb6d4b7bae31912ee9f710280bf68eced69ea2a",
        "marketing_review.pdf": "f76c1a72629c5df3fa3e33aa26f86159e3c336773bcad11656288b7ddc7dc3b2",
        "product_catalog.xlsx": "1e60bf0de29845256fa6418512f6c6a4a9ec223a8cdcd6dfac5753d59c794020",
        "sales_transactions.csv": "9b893e8aa5567f27253ba5c5588bec8d26549eb0dc30f77cae897f487dacca83",
        "store_campaign_data.xlsx": "82cdfb6b1392cf6eb69c5069a26b3af3323a652b2ad76c0cb34d4b288567b754",
        "store_operations.docx": "d694528b9c0678cf3eadc615c57348b76ebcf2278cd8899eb4fe78c1aedd2f9f",
    }
    goal = (case / "request.txt").read_bytes()
    template = (case / "template/management_template.docx").read_bytes()
    files = {name: (case / "inputs" / name).read_bytes() for name in inputs}

    def sha(raw):
        return hashlib.sha256(raw).hexdigest()

    if (
        sha(goal) != "398e7f704dc5122bd5c34ab45f6d494aaafccd60315cf8e4eafff01a32a0f678"
        or sha(template)
        != "c84662abce8042c8e976f146521661056826ba17d25c962dcdc8659138662459"
        or any(sha(raw) != inputs[name] for name, raw in files.items())
    ):
        raise ValueError("Only the approved synthetic bundle is allowed")
    question = goal.decode("utf-8-sig").strip()
    if supplement:
        if browser:
            raise ValueError("Use the original business request in the browser")
        question = (
            "请补充管理层关心的经营比较。逐门店逐月份给出实际净收入与生效目标之差（实际减目标），"
            "并分别比较各商品类别、各渠道的净收入。按营销报告的固定适用范围，分别比较每个活动在活动期和"
            "对照期的日均净收入，剔除联调日。依照库存报告，分别计算缺货与正常营业观察的平均净收入和观察数量，"
            "注意纳入无成交记录，不能推断因果。金额以分为单位。"
        )
    if live_model:
        os.environ.update(NATIVE_TEST_RETAIL_DEEPSEEK="1", R3_ENTERPRISE_REAL="1")
    else:
        os.environ.pop("R3_ENTERPRISE_REAL", None)
    mode = "live" if live_model else "offline"
    if guided:
        mode = "guided-" + mode
    proof = case / "review" / (mode + "-" + uuid4().hex[:10])
    proof.mkdir(parents=True)

    def save(name, value):
        (proof / (name + ".json")).write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    print(proof.name, flush=True)
    if browser:
        if live_model:
            raise ValueError("The Chromium fixture exercises offline models only")
        port = loopback_port()
        CONFIG["FRONTEND_HOST"] = f"http://127.0.0.1:{port}"
    save(
        "inputs",
        {
            "mode": "real" if live_model else mode,
            "guided": guided,
            "files": inputs,
            "request": question,
        },
    )
    runtime = {**CONFIG, "WORKER_DATASET_MODE": "rw"}
    runtime.pop("P3_TOKEN_BUDGET", None)
    os.environ.pop("P3_TOKEN_BUDGET", None)
    with (
        tempfile.TemporaryDirectory(dir=root / ".dataagent") as temp,
        gateway(Path(temp)) as remote,
        stack(
            Path(temp),
            remote=remote,
            production_queue=True,
            extra_env=runtime,
        ) as live,
        httpx.Client(base_url=live.base, trust_env=False, timeout=30) as api,
    ):
        print(remote.state.name, flush=True)
        live.compose("up", "-d", "publisher", "worker")
        if browser:
            import subprocess

            from tests_redis.test_p5_browser import vite

            out = proof.resolve()
            with vite(port, live.base, Path(temp).resolve()) as base:
                env = os.environ | {
                    "P5_BROWSER_BASE": base,
                    "P5_BROWSER_API": live.base,
                    "P5_BROWSER_FIXTURES": str(case.resolve()),
                    "P5_BROWSER_EVIDENCE": str(out),
                    "P5_CHROMIUM_EXECUTABLE": os.getenv(
                        "P5_CHROMIUM_EXECUTABLE",
                        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                    ),
                    "P5_RETAIL_BROWSER": "1",
                }
                with (out / "browser.log").open("wb") as log:
                    result = subprocess.run(
                        [
                            "node",
                            str(root / "node_modules/@playwright/test/cli.js"),
                            "test",
                            "--config",
                            "playwright.p5.config.ts",
                            "--trace",
                            "off",
                            "--grep",
                            "Retail integrated",
                            "--output",
                            str(out / "chromium"),
                            "--workers",
                            "1",
                        ],
                        cwd=root / "frontend",
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=380,
                        check=False,
                    )
                if result.returncode:
                    raise RuntimeError("See browser.log")
                print("Chromium verified", flush=True)
            return
        account = owner(api)

        def get(path, **kwargs):
            return api.get(
                API + path, headers=account.headers, **kwargs
            ).raise_for_status()

        def job(stage, path, body, headers=None):
            receipt = post(api, account, path, body, headers)
            save(stage + "-receipt", receipt)

            def done():
                status = (
                    api.get(receipt["status_url"], headers=account.headers)
                    .raise_for_status()
                    .json()
                )
                return (
                    status
                    if status["status"] in {"failed", "succeeded", "cancelled"}
                    else None
                )

            try:
                status = until(done, 665)
                save(stage, status)
                print(stage, status["status"], status.get("failure_code"), flush=True)
                if status["status"] != "succeeded":
                    for line in live.logs("worker").splitlines():
                        if "workflow_job_failed" in line:
                            import re

                            print(
                                re.findall(
                                    r'"(?:exception_type|error_class|error_type|failure_code|exception_class)"\s*:\s*"\w+"',
                                    line,
                                )
                            )
                    raise RuntimeError(stage)
                return receipt
            finally:
                if stage == "analysis":
                    state = journal_state(remote, account, receipt)
                    if state:
                        save("journal", state)
                        for code_id, item in state["codes"].items():
                            (proof / ("candidate-" + code_id + ".py")).write_text(
                                item["source"], encoding="utf-8", newline=""
                            )

        def confirmed_template():
            doc = upload(api, account, "management_template.docx", template)
            receipt = job(
                "template",
                "/report-templates",
                {
                    "source_id": doc,
                    "display_name": "经营分析报告",
                    "template_type": "blank_template",
                },
            )
            path = "/report-templates/" + receipt["template_id"] + "/versions/1"
            draft = get(path)
            save("template-spec", draft.json())
            source_spec = draft.json()["spec"]
            if guided and source_spec["metrics"]:
                reviewed = post(
                    api,
                    account,
                    path + "/confirm?verify_from_sources=true",
                    {},
                    {"If-Match": draft.headers["ETag"]},
                )
                save("template-reviewed", reviewed)
                agenda = reviewed["spec"]["source_review"]
                assert (
                    agenda["rules"] == source_spec["unresolved_rules"]
                    and agenda["metrics"] == source_spec["metrics"]
                )
                return reviewed["template_version_id"]
            edit = {
                k: source_spec[k]
                for k in (
                    "report_sections",
                    "metrics",
                    "metric_definitions",
                    "dimensions",
                    "comparison_methods",
                    "chart_requirements",
                    "writing_style",
                    "unresolved_rules",
                )
            }
            # Explicit review of the requested graphic in the approved Word template.
            (store_section,) = [
                s for s in edit["report_sections"] if s["title"] == "门店经营分析"
            ]
            store_section["chart_required"] = True
            edited = api.post(
                API + path.rsplit("/", 1)[0],
                json=edit,
                headers=account.headers | {"If-Match": draft.headers["ETag"]},
            ).raise_for_status()
            path = path.rsplit("/", 1)[0] + "/" + str(edited.json()["template_version"])
            draft = get(path)
            save("template-reviewed", draft.json())
            spec = post(
                api, account, path + "/confirm", {}, {"If-Match": draft.headers["ETag"]}
            )["template_version_id"]
            return spec

        spec = confirmed_template() if guided else None
        documents = [upload(api, account, n, raw) for n, raw in files.items()]
        receipt = job(
            "intake",
            "/workflows",
            {
                "goal": question
                if guided
                else "核对各部门业务规则、目标和审批，检查资料关联。",
                "document_ids": documents,
                **(
                    {"template_version_id": spec, "delivery_mode": "auto"}
                    if guided
                    else {}
                ),
            },
        )
        wf = "/workflows/" + receipt["workflow_id"]
        current = get(wf).json()
        if guided:
            save("intake-workflow", current)
            assert (
                current["delivery"]["purpose"] == "report"
                and not current["delivery"]["stop"]
            )
        base = "/extractions/" + current["extraction_id"]
        review = get(base + "/records")
        detail = review.json()
        save("review", detail["review"])
        if blockers := detail["review"]["blockers"]:
            raise RuntimeError(blockers)
        assert detail["review"]["profile"] == "source-bundle-v2"
        assert detail["review"]["commands"] == 0 and detail["status"] == "confirmed"
        assert not list(remote.state.rglob(".p1-discovery"))

        def version_ready():
            row = get(wf).json()
            if row.get("data_version_id"):
                return row["data_version_id"]
            if row["status"] in {"failed", "cancelled", "needs_review"}:
                raise RuntimeError(
                    "Publication withheld: " + str(row.get("failure_code"))
                )
            return None

        data = until(version_ready, 60)
        save("version", get("/data-versions/" + data).json())
        if guided:
            # Only observe. Neither analysis nor report can be triggered from this client.
            visited = {}

            def settled():
                current = get(wf).json()
                identifier = current["job_id"]
                if identifier not in visited:
                    visited[identifier] = current["phase"]
                    save("observed", visited)
                    print("observed", current["phase"], flush=True)
                if (
                    current["phase"] == "analysis"
                    and identifier
                    and not (proof / "analysis-receipt.json").exists()
                ):
                    save(
                        "analysis-receipt",
                        {"job_id": identifier, "workflow_id": receipt["workflow_id"]},
                    )
                return (
                    current if current["status"] not in {"running", "queued"} else None
                )

            # Covers the P3 analysis deadline plus report review and cleanup.
            final = until(settled, 1660)
            save("settled", final)
            if (proof / "analysis-receipt.json").exists():
                saved = json.loads(
                    (proof / "analysis-receipt.json").read_text(encoding="utf8")
                )
                if journal := journal_state(remote, account, saved):
                    save("journal", journal)
            print(
                "final",
                final["phase"],
                final["status"],
                final["delivery"].get("stop"),
                flush=True,
            )
            if not final.get("analysis_plan_version_id"):
                raise RuntimeError(
                    f"Analysis withheld: {final.get('failure_code')}, see settled.json"
                )
        else:
            spec = confirmed_template()
            job(
                "analysis",
                "/workflows",
                {
                    "kind": "analysis",
                    "workflow_id": wf.split("/")[-1],
                    "source_data_version_id": data,
                    "analysis_goal": question,
                    "expected_outputs": ["table", "chart"],
                },
            )
        plan = get(wf).json()["analysis_plan_version_id"]
        claims = get(wf + "/claims", params={"plan_version_id": plan}).json()["claims"]
        save("claims", claims)
        ids = [c["claim_id"] for c in claims if c["available"]]
        if not ids or len(ids) != len(claims):
            raise RuntimeError("Missing analysis results before delivery")
        if guided:
            if not final["delivery"].get("report_id"):
                raise RuntimeError("Report withheld, see settled.json and claims.json")
            receipt = {"report_id": final["delivery"]["report_id"]}
            save("report-receipt", receipt)
        else:
            receipt = job(
                "report",
                "/generated-reports",
                {
                    "workflow_id": wf.split("/")[-1],
                    "data_version_id": data,
                    "analysis_plan_version_id": plan,
                    "template_version_id": spec,
                    "claim_ids": ids,
                    "report_goal": "按管理层模板呈现核实的经营表现，说明统计范围及局限。",
                },
            )
        path = "/generated-reports/" + receipt["report_id"]
        details = get(path).json()
        save("manifest", details)
        assert (
            details["status"] == "published"
            and details["manifest"]["verification"]["passed"]
        )
        (artifact,) = details["manifest"]["artifacts"]
        path += "/artifacts/" + artifact["id"]
        raw = get(path).content
        assert sha(raw) == artifact["sha256"]
        (proof / "management.docx").write_bytes(raw)
        assert details["manifest"]["verification"]["checked_charts"] >= 1
        assert {x["verification_id"] for x in details["manifest"]["claims"]} == {
            c["latest_verification_id"] for c in claims if c["claim_id"] in ids
        }
        other = owner(api)
        assert api.get(API + path, headers=other.headers).status_code == 404
        print("verified", len(ids), len(raw), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--supplement", action="store_true")
    parser.add_argument("--guided", action="store_true")
    args = parser.parse_args()
    main(
        Path(".dataagent/enterprise-retail-ebe62609"),
        live_model=args.real,
        browser=args.browser,
        guided=args.guided,
        supplement=args.supplement,
    )
