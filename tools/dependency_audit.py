"""Classify dependency audit results and guard their manual acceptance.

Known advisories and an audit that failed for another reason are reported as warnings and
in the run summary. The CI neither fails nor waits for them; the release workflow
(``--repository``) waits for a required reviewer of the protected environment to accept
them for this release. If a required reviewer already dismissed every one of them in Code
scanning as mitigated or a false positive, the release needs no manual acceptance. A
scanner error, an incomplete report or a dependency that could not be audited is never
reported as clean: a release always asks the reviewer then, whatever was dismissed.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

# npm audit fails from this severity on (--audit-level=moderate).
NPM_SEVERITIES = ("moderate", "high", "critical")
TEXT = re.compile(r"[A-Za-z0-9@/_.:+<>=~^*|, -]{1,200}")
ADVISORY = re.compile(r"[A-Za-z0-9_.:-]{1,100}")


def text(value, pattern=TEXT):
    """Report values end up in workflow commands: reject anything that could inject one."""
    if not isinstance(value, str) or not pattern.fullmatch(value) or "::" in value:
        raise ValueError("Invalid value in dependency audit report")
    return value


def pip_advisories(data):
    if not isinstance(data, dict) or not isinstance(data.get("dependencies"), list):
        raise ValueError("Invalid pip-audit report")
    found = []
    for dependency in data["dependencies"]:
        if not isinstance(dependency, dict):
            raise ValueError("Invalid pip-audit report")
        if dependency.get("skip_reason"):
            raise ValueError("A dependency could not be audited")
        vulns = dependency.get("vulns", [])
        if not isinstance(vulns, list):
            raise ValueError("Invalid pip-audit report")
        for vulnerability in vulns:
            if not isinstance(vulnerability, dict):
                raise ValueError("Invalid pip-audit report")
            fixes = vulnerability.get("fix_versions") or []
            if not isinstance(fixes, list):
                raise ValueError("Invalid pip-audit report")
            identifier = text(vulnerability.get("id"), ADVISORY)
            found.append({"audit": "pip-audit", "package": text(dependency.get("name")),
                          "version": text(dependency.get("version")),
                          "id": identifier, "rule": identifier,
                          "fix": ", ".join(text(fix) for fix in fixes) or "none"})
    return found


def npm_advisories(data):
    if (not isinstance(data, dict) or data.get("auditReportVersion") != 2
            or not isinstance(data.get("vulnerabilities"), dict)):
        raise ValueError("Invalid npm audit report")
    found = []
    for package, entry in data["vulnerabilities"].items():
        if not isinstance(entry, dict) or not isinstance(entry.get("via"), list):
            raise ValueError("Invalid npm audit report")
        for via in entry["via"]:
            # A string names the vulnerable dependency; its advisory is listed there.
            if not isinstance(via, dict) or via.get("severity") not in NPM_SEVERITIES:
                continue
            url = via.get("url")
            linked = isinstance(url, str) and bool(url)
            identifier = url.rstrip("/").rsplit("/", 1)[-1] if linked else str(via.get("source"))
            fix = entry.get("fixAvailable")
            found.append({"audit": "npm audit", "package": text(package),
                          "version": text(via.get("range") or entry.get("range")),
                          "id": text(identifier, ADVISORY),
                          # Rule of the Code scanning alert, as tools/security_sarif.py names it.
                          "rule": text(identifier if linked else f"npm-{identifier}", ADVISORY),
                          "fix": "available" if fix else "none"})
    return found


def classify(name, outcome, path, parser):
    """Advisories of a failed audit, or an error when the failure is not explained by them."""
    if outcome == "success":
        return []
    if outcome != "failure":
        raise ValueError(f"{name} did not run ({outcome})")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError(f"{name} failed without a readable report") from None
    found = parser(data)
    if not found:
        raise ValueError(f"{name} failed without reporting an advisory")
    return found


def unique(advisories):
    seen, result = set(), []
    for item in advisories:
        key = (item["audit"], item["package"], item["id"])
        if key not in seen:
            seen.add(key)
            result.append(item)
    return sorted(result, key=lambda item: (item["audit"], item["package"], item["id"]))


def summary(advisories, release, errors=()):
    if errors:
        lines = ["## Incomplete dependency audit" + (" awaiting acceptance" if release else ""), "",
                 "Not every dependency could be checked, so advisories may be missing below. "
                 + ("A required reviewer of the `dependency-findings` environment can still accept this "
                    "for this release under **Review deployments**; **Reject** ends it without a publication. "
                    "To repeat the audit, reject and start the release again." if release else
                    "This does not block this run; re-run the job to repeat the audit."), ""]
        lines += [f"- {error}" for error in errors]
        if not advisories:
            return "\n".join(lines) + "\n"
    elif release:
        lines = ["## Dependency advisories awaiting acceptance", "",
                 "The audits completed and found only the known advisories below. "
                 "A required reviewer of the `dependency-findings` environment can accept them "
                 "for this release under **Review deployments**; **Reject** ends it without a publication."]
    else:
        lines = ["## Known dependency advisories", "",
                 "The audits completed and found only the known advisories below. They do not block "
                 "this run; please check them. A release asks for their acceptance."]
    lines += ["", "| Audit | Package | Version | Advisory | Fixed versions |", "| --- | --- | --- | --- | --- |"]
    lines += [f"| {item['audit']} | {item['package']} | {item['version']} | {item['id']} | {item['fix']} |"
              for item in advisories]
    return "\n".join(lines) + "\n"


def dismissed_summary(covered):
    lines = ["## Dependency advisories accepted through dismissed Code scanning alerts", "",
             "The audits completed and found only the known advisories below. A required reviewer "
             "of the `dependency-findings` environment dismissed each of them in Code scanning, so "
             "this release needs no manual acceptance. Reopening an alert requires it again.", "",
             "| Audit | Package | Version | Advisory | Alert | Dismissed by | Reason |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    lines += [f"| {item['audit']} | {item['package']} | {item['version']} | {item['id']} | "
              f"#{alert['number']} | {alert['login']} | {alert['reason']} |" for item, alert in covered]
    return "\n".join(lines) + "\n"


def command_classify(args):
    advisories, errors = [], []
    for name, outcome, path, parser in (
            ("pip-audit", args.pip_audit_outcome, args.pip_audit, pip_advisories),
            ("npm audit", args.npm_audit_outcome, args.npm_audit, npm_advisories)):
        try:
            advisories += classify(name, outcome, path, parser)
        except ValueError as error:
            message = str(error)
            errors.append(message if message.startswith(name) else f"{name}: {message}")
    for error in errors:
        print(f"::warning title=Incomplete dependency audit::{error}")
    advisories = unique(advisories)
    for item in advisories:
        print(f"::warning title={item['audit']} advisory {item['id']}::"
              f"{item['package']} {item['version']}; fixed versions: {item['fix']}")
    covered, missing = None, []
    if advisories and args.repository:
        try:
            covered, missing = dismissals(advisories, args.repository, args.environment,
                                          os.environ.get("GH_TOKEN", ""))
        except (OSError, ValueError) as error:
            # Never an acceptance: without a verified dismissal the reviewer decides.
            print("::warning title=Dependency findings::Dismissed Code scanning alerts could not be "
                  f"checked ({type(error).__name__}); the advisories await manual acceptance")
    dismissed = covered is not None and not missing and not errors
    accept = bool(advisories or errors) and not dismissed
    if args.summary and (advisories or errors):
        with open(args.summary, "a", encoding="utf-8") as handle:
            if dismissed:
                handle.write(dismissed_summary(covered))
            else:
                handle.write(summary(advisories, bool(args.repository), errors))
                if missing:
                    handle.write("\nNot dismissed by a required reviewer of `dependency-findings`: "
                                 + ", ".join(item["id"] for item in missing) + "\n")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as handle:
            handle.write(f"accept={'true' if accept else 'false'}\n")
            handle.write(f"dismissed={'true' if dismissed else 'false'}\n")
            handle.write(f"incomplete={'true' if errors else 'false'}\n")
            handle.write("advisories=" + ",".join(item["id"] for item in advisories) + "\n")
    return 0


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


API = "https://api.github.com"
LINK = re.compile(r'<(https://api\.github\.com/[^>\s]+)>;\s*rel="next"')
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
# Message of an audit alert, see tools/security_sarif.py: "<origin>: <package> <version>; advisory <id>; ..."
ALERT_MESSAGE = re.compile(r"[^:;]+: (\S+) [^;]+; advisory ([A-Za-z0-9_.:-]{1,100});")
# Only these reasons state that the finding does not apply here; "won't fix" does not.
DISMISSAL_REASONS = frozenset({"mitigated", "false positive"})
ALERT_PAGES = 10


def api_get(url, token):
    """JSON of a GitHub API request and the URL of the next page, if any."""
    request = Request(url, headers={**({"Authorization": "Bearer " + token} if token else {}),
                                    "Accept": "application/vnd.github+json",
                                    "X-GitHub-Api-Version": "2022-11-28"})
    with build_opener(NoRedirect()).open(request, timeout=15) as response:
        match = LINK.search(response.headers.get("Link") or "")
        return json.load(response), match[1] if match else None


def environment(repository, name, token):
    try:
        return api_get(f"{API}/repos/{repository}/environments/{name}", token)[0]
    except HTTPError as error:
        if error.code == 404:
            return None
        raise


def reviewer_logins(data):
    """Logins of the users that are required reviewers of a protected environment.

    Teams are left out: their members cannot be verified with the workflow token.
    """
    if not protected(data):
        return set()
    return {reviewer["reviewer"]["login"].lower()
            for rule in data["protection_rules"]
            if isinstance(rule, dict) and rule.get("type") == "required_reviewers"
            for reviewer in rule.get("reviewers") or []
            if isinstance(reviewer, dict) and reviewer.get("type") == "User"
            and isinstance(reviewer.get("reviewer"), dict)
            and isinstance(reviewer["reviewer"].get("login"), str)
            and LOGIN.fullmatch(reviewer["reviewer"]["login"])}


def dismissed_alerts(repository, tool, token):
    url = f"{API}/repos/{repository}/code-scanning/alerts?state=dismissed&per_page=100&tool_name={quote(tool)}"
    alerts = []
    for _ in range(ALERT_PAGES):
        page, url = api_get(url, token)
        if not isinstance(page, list):
            raise ValueError("Invalid Code scanning response")
        alerts += page
        if url is None:
            return alerts
    raise ValueError("Too many dismissed Code scanning alerts")


def dismissal(alert, item, reviewers):
    """The verified dismissal of ``item`` by a required reviewer, or None."""
    if not isinstance(alert, dict) or alert.get("state") != "dismissed":
        return None
    rule, tool = alert.get("rule"), alert.get("tool")
    by = alert.get("dismissed_by")
    instance = alert.get("most_recent_instance")
    message = instance.get("message") if isinstance(instance, dict) else None
    match = ALERT_MESSAGE.match(message.get("text") or "") if isinstance(message, dict) else None
    number = alert.get("number")
    login = by.get("login") if isinstance(by, dict) else None
    if not (isinstance(rule, dict) and rule.get("id") == item["rule"]
            and isinstance(tool, dict) and tool.get("name") == item["audit"]
            and match and match[1] == item["package"] and match[2] == item["rule"]
            and alert.get("dismissed_reason") in DISMISSAL_REASONS
            and isinstance(login, str) and LOGIN.fullmatch(login) and login.lower() in reviewers
            and type(number) is int and number > 0):
        return None
    return {"number": number, "login": login, "reason": alert["dismissed_reason"]}


def dismissals(advisories, repository, name, token):
    """Advisories dismissed by a required reviewer of ``name`` and those that are not."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not re.fullmatch(r"[a-z0-9-]+", name):
        raise ValueError("Invalid repository or environment")
    reviewers = reviewer_logins(environment(repository, name, token))
    if not reviewers:
        return [], list(advisories)
    alerts = {tool: dismissed_alerts(repository, tool, token) for tool in sorted({item["audit"] for item in advisories})}
    covered, missing = [], []
    for item in advisories:
        found = next((result for alert in alerts[item["audit"]]
                      if (result := dismissal(alert, item, reviewers))), None)
        if found:
            covered.append((item, found))
        else:
            missing.append(item)
    return covered, missing


def protected(data):
    """Only reviewers can accept: no admin bypass and at least one required reviewer."""
    if not isinstance(data, dict) or data.get("can_admins_bypass") is not False:
        return False
    rules = data.get("protection_rules")
    return isinstance(rules, list) and any(
        isinstance(rule, dict) and rule.get("type") == "required_reviewers" and rule.get("reviewers")
        for rule in rules)


def command_require_reviewers(args):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args.repository) or not re.fullmatch(r"[a-z0-9-]+", args.environment):
        print("::error title=Protected environment::Invalid repository or environment")
        return 1
    if not protected(environment(args.repository, args.environment, os.environ.get("GH_TOKEN", ""))):
        # GitHub creates a missing environment without rules and starts the job at once.
        print(f"::error title=Protected environment::Environment {args.environment} needs required reviewers "
              "and no administrator bypass; this approval was not used")
        return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    classify_parser = commands.add_parser("classify")
    classify_parser.add_argument("--pip-audit-outcome", required=True)
    classify_parser.add_argument("--pip-audit", required=True)
    classify_parser.add_argument("--npm-audit-outcome", required=True)
    classify_parser.add_argument("--npm-audit", required=True)
    classify_parser.add_argument("--summary")
    classify_parser.add_argument("--github-output")
    # Release workflow: dismissals by required reviewers of the environment are checked.
    classify_parser.add_argument("--repository")
    classify_parser.add_argument("--environment", default="dependency-findings")
    guard = commands.add_parser("require-reviewers")
    guard.add_argument("--repository", required=True)
    guard.add_argument("--environment", required=True)
    args = parser.parse_args(argv)
    return command_classify(args) if args.command == "classify" else command_require_reviewers(args)


if __name__ == "__main__":
    sys.exit(main())
