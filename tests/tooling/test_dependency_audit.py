"""Dependency advisories and failed audits only warn in the CI and await a reviewer in a release."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest
import yaml

from tools import dependency_audit
from tools.dependency_audit import main, protected

ROOT = Path(__file__).resolve().parents[2]
ORJSON = {"dependencies": [
    {"name": "pytest", "version": "9.2.0", "vulns": []},
    {"name": "orjson", "version": "3.13.0", "vulns": [
        {"id": "PYSEC-2026-4404", "fix_versions": [], "aliases": ["GHSA-gxwc-9pfr-x84p"], "description": "x"},
        {"id": "PYSEC-2026-4403", "fix_versions": ["3.13.1"], "description": "y"}]}], "fixes": []}
NPM_CLEAN = {"auditReportVersion": 2, "vulnerabilities": {}, "metadata": {}}
NPM_FINDING = {"auditReportVersion": 2, "vulnerabilities": {
    "vite": {"name": "vite", "range": "<8.4.1", "fixAvailable": True,
             "via": [{"source": 1, "url": "https://github.com/advisories/GHSA-aaaa-bbbb-cccc", "severity": "high", "range": "<8.4.1"}]},
    "rollup": {"name": "rollup", "range": "*", "fixAvailable": False,
               "via": ["vite", {"source": 2, "url": "https://github.com/advisories/GHSA-dddd-eeee-ffff", "severity": "low", "range": "*"}]}}}


def run(tmp_path, pip=(ORJSON, "failure"), npm=(NPM_CLEAN, "success"), repository=None):
    files = {}
    for name, (data, _) in {"pip": pip, "npm": npm}.items():
        files[name] = tmp_path / f"{name}.json"
        if data is not None:
            files[name].write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    summary, output = tmp_path / "summary.md", tmp_path / "output"
    out = StringIO()
    with redirect_stdout(out):
        code = main(["classify", "--pip-audit-outcome", pip[1], "--pip-audit", str(files["pip"]),
                     "--npm-audit-outcome", npm[1], "--npm-audit", str(files["npm"]),
                     "--summary", str(summary), "--github-output", str(output)]
                    + (["--repository", repository] if repository else []))
    read = lambda path: path.read_text(encoding="utf-8") if path.exists() else ""
    return code, out.getvalue(), read(summary), read(output)


def test_known_advisories_of_a_complete_audit_are_reported_without_waiting(tmp_path):
    code, log, summary, output = run(tmp_path)
    assert code == 0
    assert "accept=true" in output and "dismissed=false" in output
    assert "advisories=PYSEC-2026-4403,PYSEC-2026-4404" in output
    assert log.count("::warning") == 2
    assert "::warning title=pip-audit advisory PYSEC-2026-4404::orjson 3.13.0; fixed versions: none" in log
    assert "| pip-audit | orjson | 3.13.0 | PYSEC-2026-4403 | 3.13.1 |" in summary
    assert "do not block this run" in summary and "awaiting acceptance" not in summary
    # Advisory texts are not copied into logs.
    assert "description" not in log + summary


def test_npm_advisories_from_the_failing_severity_on_are_reported(tmp_path):
    code, log, summary, output = run(tmp_path, pip=(ORJSON | {"dependencies": []}, "success"),
                                     npm=(NPM_FINDING, "failure"))
    assert code == 0 and "accept=true" in output and "advisories=GHSA-aaaa-bbbb-cccc\n" in output
    assert "| npm audit | vite | <8.4.1 | GHSA-aaaa-bbbb-cccc | available |" in summary
    assert "GHSA-dddd-eeee-ffff" not in log + summary


def test_passing_audits_of_a_release_need_no_acceptance(tmp_path):
    code, log, summary, output = checked(tmp_path, GitHub(), pip=({"dependencies": []}, "success"))
    assert (code, log, summary) == (0, "", "") and "accept=false" in output and "incomplete=false" in output


def test_passing_audits_need_no_acceptance(tmp_path):
    code, log, summary, output = run(tmp_path, pip=({"dependencies": []}, "success"))
    assert (code, log, summary) == (0, "", "") and "accept=false" in output


INCOMPLETE = pytest.mark.parametrize("pip,npm", [
    ((None, "failure"), (NPM_CLEAN, "success")),                                     # no report
    (("not json", "failure"), (NPM_CLEAN, "success")),                              # broken report
    (({"dependencies": []}, "failure"), (NPM_CLEAN, "success")),                    # failed without advisory
    (({"dependencies": [{"name": "x", "version": "1", "skip_reason": "not on PyPI"}]}, "failure"),
     (NPM_CLEAN, "success")),                                                       # not audited
    ((ORJSON, "failure"), ({"error": {"code": "ENOAUDIT"}}, "failure")),            # npm error
    ((ORJSON, "failure"), (NPM_CLEAN, "skipped")),                                  # audit did not run
    (({"dependencies": [{"name": "x::set-output", "version": "1", "vulns": [{"id": "A"}]}]}, "failure"),
     (NPM_CLEAN, "success")),                                                       # workflow command injection
], ids=["missing", "broken", "empty", "skipped-dependency", "npm-error", "not-run", "injection"])


@INCOMPLETE
def test_scanner_errors_and_incomplete_reports_only_warn_in_the_ci(tmp_path, pip, npm):
    code, log, summary, output = run(tmp_path, pip=pip, npm=npm)
    assert code == 0 and "::error" not in log
    # Never reported as clean: the reason is an annotation and stands in the summary.
    assert "::warning title=Incomplete dependency audit::" in log
    assert "## Incomplete dependency audit\n" in summary and "does not block this run" in summary
    assert "accept=true\n" in output and "incomplete=true\n" in output
    assert "set-output" not in log + summary + output


@INCOMPLETE
def test_scanner_errors_and_incomplete_reports_ask_the_reviewer_of_a_release(tmp_path, pip, npm):
    # The advisories found are all dismissed: the incomplete audit alone requires the acceptance.
    code, log, summary, output = checked(tmp_path, GitHub(), pip=pip, npm=npm)
    assert code == 0 and "::error" not in log and "::warning title=Incomplete dependency audit::" in log
    assert "accept=true\n" in output and "dismissed=false\n" in output and "incomplete=true\n" in output
    assert "Incomplete dependency audit awaiting acceptance" in summary
    assert "\n- pip-audit" in summary or "\n- npm audit" in summary
    assert "set-output" not in log + summary + output


def test_a_failed_audit_does_not_hide_the_advisories_of_the_other_one(tmp_path):
    code, log, summary, output = checked(tmp_path, GitHub([]), npm=(None, "failure"))
    assert code == 0 and "advisories=PYSEC-2026-4403,PYSEC-2026-4404\n" in output
    assert "- npm audit failed without a readable report" in summary
    assert "| pip-audit | orjson | 3.13.0 | PYSEC-2026-4404 | none |" in summary


@pytest.mark.parametrize("data,expected", [
    ({"can_admins_bypass": False, "protection_rules": [
        {"type": "required_reviewers", "reviewers": [{"type": "User", "reviewer": {"login": "owner"}}]}]}, True),
    ({"can_admins_bypass": True, "protection_rules": [
        {"type": "required_reviewers", "reviewers": [{"type": "User"}]}]}, False),
    ({"can_admins_bypass": False, "protection_rules": [{"type": "required_reviewers", "reviewers": []}]}, False),
    ({"can_admins_bypass": False, "protection_rules": [{"type": "wait_timer", "wait_timer": 5}]}, False),
    ({"can_admins_bypass": False, "protection_rules": []}, False),
    (None, False),
], ids=["reviewers", "admin-bypass", "no-reviewer", "timer-only", "no-rules", "missing"])
def test_only_a_reviewer_protected_environment_can_accept_advisories(data, expected):
    assert protected(data) is expected
    out = StringIO()
    with patch.object(dependency_audit, "environment", return_value=data), redirect_stdout(out):
        code = main(["require-reviewers", "--repository", "owner/repo", "--environment", "dependency-findings"])
    assert code == (0 if expected else 1)
    assert ("::error" in out.getvalue()) is not expected


def test_a_daily_scan_of_main_refreshes_code_scanning_without_other_jobs():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    # PyYAML reads the "on" key as True.
    assert workflow[True]["schedule"] == [{"cron": "23 4 * * *"}]
    jobs = workflow["jobs"]
    assert "if" not in jobs["security"]
    for key in ("tests", "frontend", "integration", "release_metadata", "required"):
        assert "github.event_name != 'schedule'" in jobs[key]["if"], key
    # The cleanup never starts from the schedule; releases have their own workflow.
    for key in ("reuse", "clean_changelog"):
        assert "github.event_name == 'workflow_dispatch'" in jobs[key]["if"] or "github.event_name == 'push'" in jobs[key]["if"], key


def load(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))["jobs"]


def test_the_ci_warns_about_known_advisories_but_waits_for_nobody():
    jobs = load("ci.yml")
    security = jobs["security"]
    steps = {step.get("id"): step for step in security["steps"]}
    assert steps["audit"]["continue-on-error"] and steps["npm_audit"]["continue-on-error"]
    assert '--json > "$RUNNER_TEMP/npm-audit.json"' in steps["npm_audit"]["run"]
    classify = steps["dependency_findings"]
    assert "dependency_audit.py classify" in classify["run"] and "--repository" not in classify["run"]
    assert '--summary "$GITHUB_STEP_SUMMARY"' in classify["run"]
    enforce = security["steps"][-1]["run"]
    # Every other scanner stays mandatory; a failed audit passes only once it was reported.
    for name in ("BANDIT", "SEMGREP_TOOLS", "SEMGREP_RULES", "SEMGREP", "SECRETS", "REPORTS", "UPLOAD", "FINDINGS"):
        assert f'test "${name}" = success' in enforce
    assert ('if [ "$REPORTED" != true ]; then\n  test "$AUDIT" = success\n'
            '  test "$NPM_AUDIT" = success\nfi') in enforce
    assert security["permissions"] == {"contents": "read", "actions": "read", "security-events": "write"}
    reports = steps["reports"]["run"]
    assert '--npm-audit "$RUNNER_TEMP/npm-audit.json"' in reports
    assert "security" in jobs["required"]["needs"]
    assert 'test "$SECURITY" = success' in jobs["required"]["steps"][0]["run"]
    assert not any("environment" in job for job in jobs.values())


def test_a_release_audits_again_and_waits_for_a_reviewer_before_the_build():
    jobs = load("release.yml")
    audit = jobs["audit"]
    assert audit["needs"] == "verify"
    assert audit["permissions"] == {"contents": "read", "actions": "read", "security-events": "read"}
    steps = {step.get("id"): step for step in audit["steps"]}
    ci = {step.get("id"): step for step in load("ci.yml")["security"]["steps"]}
    for name in ("audit", "npm_audit"):
        assert steps[name]["continue-on-error"] and steps[name]["run"] == ci[name]["run"]
        # A hanging scanner ends before the job does, so the reviewer is still asked.
        assert steps[name]["timeout-minutes"] < audit["timeout-minutes"]
        assert ci[name]["timeout-minutes"] == steps[name]["timeout-minutes"]
    install = next(step for step in audit["steps"] if step.get("name") == "Install security tools")
    assert install["continue-on-error"] is True
    # Only a failed classification itself, without a result to decide on, ends the release.
    classify = steps["classify"]
    assert "continue-on-error" not in classify
    assert '--repository "$REPOSITORY" --environment dependency-findings' in classify["run"]
    assert classify["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert classify["env"]["REPOSITORY"] == "${{ github.repository }}"
    accept = jobs["dependency_findings"]
    assert accept["environment"] == "dependency-findings" and accept["needs"] == "audit"
    assert accept["if"] == "needs.audit.outputs.accept == 'true'"
    assert accept["permissions"] == {"contents": "read", "actions": "read"}
    assert "require-reviewers" in accept["steps"][-1]["run"]
    # Only an acceptance, or an audit that needs none, leads to the build and the publication.
    bundle = jobs["bundle"]
    assert bundle["needs"] == ["verify", "audit", "dependency_findings"]
    assert bundle["if"] == (
        "${{ !cancelled() && needs.verify.result == 'success' && needs.audit.result == 'success' && "
        "((needs.audit.outputs.accept == 'true' && needs.dependency_findings.result == 'success') || "
        "(needs.audit.outputs.accept == 'false' && needs.dependency_findings.result == 'skipped')) }}")
    assert jobs["publish"]["if"] == (
        "${{ !cancelled() && needs.verify.result == 'success' && needs.bundle.result == 'success' }}")


# Dismissed Code scanning alerts --------------------------------------------------------------
ENVIRONMENT = {"can_admins_bypass": False, "protection_rules": [
    {"type": "required_reviewers", "reviewers": [{"type": "User", "reviewer": {"login": "Owner"}},
                                                 {"type": "Team", "reviewer": {"slug": "maintainers"}}]}]}


def alert(number, rule, package="orjson", version="3.13.0", *, tool="pip-audit", by="owner",
          reason="mitigated", state="dismissed"):
    origin = ("Resolved transitive dependency of the audited requirements" if tool == "pip-audit"
              else "Resolved transitive dependency of frontend/package.json")
    tail = "fixed versions: not available." if tool == "pip-audit" else "fix: available."
    return {"number": number, "state": state, "dismissed_reason": reason,
            "dismissed_by": {"login": by} if by else None, "dismissed_comment": "::error::not copied",
            "rule": {"id": rule}, "tool": {"name": tool},
            "most_recent_instance": {"message": {"text": f"{origin}: {package} {version}; advisory {rule}; {tail}"}}}


ORJSON_ALERTS = [alert(17, "PYSEC-2026-4403"), alert(15, "PYSEC-2026-4404")]


class GitHub:
    """GitHub API double: an environment and dismissed alerts per tool, in pages."""
    def __init__(self, alerts=ORJSON_ALERTS, environment=ENVIRONMENT, page_size=100, error=None):
        self.alerts, self.environment, self.page_size, self.error = alerts, environment, page_size, error
        self.urls = []

    def __call__(self, url, token):
        self.urls.append(url)
        assert token == "token"
        if self.error:
            raise self.error
        if "/environments/" in url:
            assert url == "https://api.github.com/repos/owner/repo/environments/dependency-findings"
            return self.environment, None
        assert "/repos/owner/repo/code-scanning/alerts?state=dismissed&per_page=100&tool_name=" in url
        tool = url.split("tool_name=")[1].split("&")[0].replace("%20", " ")
        page = int(url.split("&page=")[1]) if "&page=" in url else 1
        rows = [item for item in self.alerts if item["tool"]["name"] == tool]
        chunk = rows[(page - 1) * self.page_size:page * self.page_size]
        more = page * self.page_size < len(rows)
        base = url.split("&page=")[0]
        return chunk, f"{base}&page={page + 1}" if more else None


def checked(tmp_path, github, **kwargs):
    with patch.object(dependency_audit, "api_get", github), patch.dict("os.environ", {"GH_TOKEN": "token"}):
        return run(tmp_path, repository="owner/repo", **kwargs)


def test_advisories_dismissed_by_a_required_reviewer_need_no_manual_acceptance(tmp_path):
    code, log, summary, output = checked(tmp_path, GitHub())
    assert code == 0
    assert "accept=false" in output and "dismissed=true" in output
    assert "advisories=PYSEC-2026-4403,PYSEC-2026-4404" in output
    # The advisories stay visible as warnings and in the summary, with who dismissed them.
    assert log.count("::warning title=pip-audit advisory") == 2
    assert "accepted through dismissed Code scanning alerts" in summary
    assert "| pip-audit | orjson | 3.13.0 | PYSEC-2026-4403 | #17 | owner | mitigated |" in summary
    assert "| pip-audit | orjson | 3.13.0 | PYSEC-2026-4404 | #15 | owner | mitigated |" in summary
    # The free-text dismissal comment never reaches logs or the summary.
    assert "not copied" not in log + summary


@pytest.mark.parametrize("github", [
    GitHub([ORJSON_ALERTS[0], alert(15, "PYSEC-2026-4404", by="collaborator")]),
    GitHub([ORJSON_ALERTS[0], alert(15, "PYSEC-2026-4404", by=None)]),
    GitHub([ORJSON_ALERTS[0], alert(15, "PYSEC-2026-4404", reason="won't fix")]),
    GitHub([ORJSON_ALERTS[0], alert(15, "PYSEC-2026-4404", reason="used in tests")]),
    GitHub([ORJSON_ALERTS[0], alert(15, "PYSEC-2026-4404", package="ujson")]),
    GitHub([ORJSON_ALERTS[0], alert(15, "PYSEC-2026-4404", state="open")]),
    GitHub([ORJSON_ALERTS[0]]),
    GitHub(environment={**ENVIRONMENT, "can_admins_bypass": True}),
    GitHub(environment={"can_admins_bypass": False, "protection_rules": [
        {"type": "required_reviewers", "reviewers": [{"type": "Team", "reviewer": {"slug": "owner"}}]}]}),
    GitHub(environment=None),
], ids=["other-user", "no-user", "wont-fix", "used-in-tests", "other-package", "reopened", "not-dismissed",
        "admin-bypass", "team-only", "no-environment"])
def test_without_a_reviewer_dismissal_of_every_advisory_the_release_waits_for_acceptance(tmp_path, github):
    code, log, summary, output = checked(tmp_path, github)
    assert code == 0 and "accept=true" in output and "dismissed=false" in output
    assert "awaiting acceptance" in summary
    assert "Not dismissed by a required reviewer of `dependency-findings`: " in summary
    assert "PYSEC-2026-4404" in summary.split("Not dismissed by")[1]


@pytest.mark.parametrize("error", [
    HTTPError("https://api.github.com", 403, "Resource not accessible by integration", None, None),
    URLError("timed out"), TimeoutError(), ValueError("Expecting value")],
    ids=["forbidden", "unreachable", "timeout", "invalid-json"])
def test_a_failed_lookup_never_accepts_and_leaves_the_decision_to_the_reviewer(tmp_path, error):
    code, log, summary, output = checked(tmp_path, GitHub(error=error))
    assert code == 0 and "accept=true" in output and "dismissed=false" in output
    assert "::warning title=Dependency findings::Dismissed Code scanning alerts could not be checked" in log
    assert "awaiting acceptance" in summary


def test_dismissed_alerts_are_read_across_pages_but_not_without_limit(tmp_path):
    other = [alert(100 + index, f"PYSEC-2026-{index}", package="other") for index in range(5)]
    github = GitHub(other + ORJSON_ALERTS, page_size=2)
    assert "dismissed=true" in checked(tmp_path, github)[3]
    assert sum("code-scanning" in url for url in github.urls) == 4
    many = GitHub([alert(1000 + index, f"PYSEC-2027-{index}", package="other") for index in range(30)]
                  + ORJSON_ALERTS, page_size=3)
    (tmp_path / "many").mkdir()
    code, log, _, output = checked(tmp_path / "many", many)
    assert "accept=true" in output and "could not be checked (ValueError)" in log


def test_npm_advisories_match_the_rule_names_of_their_code_scanning_alerts(tmp_path):
    finding = {"auditReportVersion": 2, "vulnerabilities": {
        "vite": {"name": "vite", "range": "<8.4.1", "fixAvailable": True,
                 "via": [{"source": 1, "url": "https://github.com/advisories/GHSA-aaaa-bbbb-cccc",
                          "severity": "high", "range": "<8.4.1"}]},
        "esbuild": {"name": "esbuild", "range": "<1", "fixAvailable": False,
                    "via": [{"source": 77, "severity": "moderate", "range": "<1"}]}}}
    github = GitHub([alert(3, "GHSA-aaaa-bbbb-cccc", "vite", "<8.4.1", tool="npm audit", reason="false positive"),
                     alert(4, "npm-77", "esbuild", "<1", tool="npm audit")])
    code, _, summary, output = checked(tmp_path, github, pip=({"dependencies": []}, "success"),
                                       npm=(finding, "failure"))
    assert code == 0 and "dismissed=true" in output and "accept=false" in output
    assert "| npm audit | esbuild | <1 | 77 | #4 | owner | mitigated |" in summary
    assert "| npm audit | vite | <8.4.1 | GHSA-aaaa-bbbb-cccc | #3 | owner | false positive |" in summary


def test_without_a_repository_no_api_request_is_made(tmp_path):
    with patch.object(dependency_audit, "api_get", side_effect=AssertionError("no request")):
        code, _, _, output = run(tmp_path)
    assert code == 0 and "accept=true" in output and "dismissed=false" in output


def test_api_requests_send_the_token_only_to_github_and_follow_no_redirects():
    assert dependency_audit.API == "https://api.github.com"
    assert dependency_audit.LINK.search('<https://evil.example/x>; rel="next"') is None
    response = type("Response", (), {"headers": {"Link": '<https://api.github.com/next?page=2>; rel="next"'},
                                     "__enter__": lambda self: self, "__exit__": lambda self, *a: None,
                                     "read": lambda self, *a: b"[]"})()
    opener = type("Opener", (), {})()
    seen = {}
    def open_(request, timeout):
        seen.update(url=request.full_url, auth=request.get_header("Authorization"), timeout=timeout)
        return response
    opener.open = open_
    with patch.object(dependency_audit, "build_opener", return_value=opener) as build:
        data, following = dependency_audit.api_get("https://api.github.com/repos/o/r/code-scanning/alerts", "token")
    assert isinstance(build.call_args.args[0], dependency_audit.NoRedirect)
    assert (data, following) == ([], "https://api.github.com/next?page=2")
    assert seen == {"url": "https://api.github.com/repos/o/r/code-scanning/alerts", "auth": "Bearer token", "timeout": 15}
