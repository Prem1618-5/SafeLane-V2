"""Deterministic pre-scan of the lines a change adds. Regex only: fast, free and explainable.

These are hints about risky text, not proof that code can be attacked.
"""
import logging
import re

from safelane import diffs
from safelane.contracts import SecurityFinding

logger = logging.getLogger("safelane.fabric.security_preflight")

SECURITY_PENALTIES = {"info": 0, "warning": 8, "critical": 25}
MAX_SECURITY_PENALTY = 40

_CWE = "https://cwe.mitre.org/data/definitions/{}.html"
_PWN = "https://securitylab.github.com/research/github-actions-preventing-pwn-requests/"
_ACTIONS = "https://docs.github.com/en/actions/security-guides/security-hardening-for-github-actions"

SECRET_PATTERNS = [
    (r"-----BEGIN[A-Z ]{0,40}PRIVATE KEY-----", "Private key PEM block exposed", _CWE.format(798)),
    (r"\bgh[pousr]_[A-Za-z0-9]{36,}", "GitHub token exposed", _CWE.format(798)),
    (r"\bgithub_pat_[A-Za-z0-9_]{40,}", "GitHub fine-grained token exposed", _CWE.format(798)),
    (r"\bsk-(?:(?:proj|svcacct|admin|ant)-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,})", "AI provider secret key exposed", _CWE.format(798)),
    (r"\bAKIA[0-9A-Z]{16}", "AWS Access Key ID exposed", _CWE.format(798)),
    (r"\bxox[bpras]-[A-Za-z0-9-]{10,}", "Slack token exposed", _CWE.format(798)),
]

# Broader net: group 1 is the value, so known placeholders can be skipped one by one.
GENERIC_SECRET_PATTERNS = [
    (r"(?i)(?:password|passwd|pwd)[\"']?\s*[:=]\s*[\"']([^\"']{4,})[\"']", "Hardcoded password literal", _CWE.format(259)),
    (r"(?i)(?:secret|api[_-]?key|access[_-]?key|credential)[\"']?\s*[:=]\s*[\"']([^\"']{8,})[\"']", "Hardcoded secret/API key literal", _CWE.format(798)),
    (r"(?i)(?:auth[_-]?token|bearer)[\"']?\s*[:=]\s*[\"']([^\"']{8,})[\"']", "Hardcoded auth token literal", _CWE.format(798)),
]

PLACEHOLDER_VALUES = {
    "changeme", "change_me", "change-me", "xxx", "xxxx", "xxxxxxxx",
    "your-api-key-here", "your_api_key_here", "your-secret-here", "your_secret_here",
    "your-password-here", "your_password_here", "your-token-here", "your_token_here",
    "<password>", "<secret>", "<token>", "<api_key>",
    "placeholder", "example", "test", "dummy", "replace_me", "replace-me", "todo", "fixme",
}

# Every repetition is bounded: an unbounded one lets a crafted file make the scan quadratic.
# (rule id, severity, remediation, [(pattern, description, reference)])
RULES = [
    ("cicd_hardening_critical", "critical", "Restrict permissions or avoid dangerous workflow configurations.", [
        (r"permissions:\s*write-all", "Excessive CI/CD permissions (write-all)", _ACTIONS),
    ]),
    ("cicd_hardening_warning", "warning", "Pin GitHub actions to a SHA or avoid piping curl/wget to sh.", [
        (r"uses:\s*[\w.-]+/[\w./-]+@(?![a-f0-9]{40}\b)[\w./-]+", "Unpinned GitHub action (use commit SHA)", _ACTIONS),
        (r"curl.{0,300}?\|\s{0,20}(?:sudo\s+)?(?:sh|bash)\b", "curl piped to shell", _CWE.format(78)),
        (r"wget.{0,300}?\|\s{0,20}(?:sudo\s+)?(?:sh|bash)\b", "wget piped to shell", _CWE.format(78)),
    ]),
    ("code_execution", "warning", "Use safer alternatives for dynamic execution or deserialization.", [
        # (?<![\w.]) keeps method calls such as model.eval() and cursor.exec() out.
        (r"(?<![\w.])eval\(", "Use of eval()", _CWE.format(95)),
        (r"(?<![\w.])exec\(", "Use of exec()", _CWE.format(95)),
        (r"subprocess\.(?:run|Popen|call|check_call|check_output)\([^)]{0,1000}?shell=True", "subprocess with shell=True", _CWE.format(78)),
        (r"pickle\.loads\(", "Use of pickle.loads()", _CWE.format(502)),
        (r"yaml\.load\((?!.{0,300}SafeLoader)", "yaml.load() without SafeLoader", _CWE.format(502)),
    ]),
    ("transport_auth", "warning", "Enable SSL and hostname verification.", [
        (r"verify=False", "SSL verification disabled", _CWE.format(295)),
        (r"--no-check-certificate", "SSL verification disabled in command", _CWE.format(295)),
        (r"ssl\.CERT_NONE", "SSL certificate validation disabled", _CWE.format(295)),
        (r"check_hostname\s*=\s*False", "Hostname verification disabled", _CWE.format(297)),
    ]),
]

_LLM = "https://genai.owasp.org/llmrisk/llm01-prompt-injection/"
PROMPT_INJECTION_PATTERNS = [
    (r"(?i)ignore (?:all )?(?:previous|prior) instructions", "Potential prompt injection: 'ignore previous instructions'", _LLM),
    (r"(?i)\byou are now (?:a|an|in|the)\b", "Potential prompt injection: 'you are now'", _LLM),
    (r"(?im)^\s*system:\s+you\b", "Potential prompt injection: fake system message", _LLM),
    (r"<\|im_start\|>", "Potential prompt injection marker", _LLM),
]


CODE_SUFFIXES = (".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".java", ".rb")


def _is_test(path: str) -> bool:
    parts = path.split("/")
    return any(x in ("test", "tests", "__tests__") for x in parts[:-1]) or parts[-1].startswith("test_")


def _added_text(diff: str, changed_files: list[str]) -> list[tuple[str, list[tuple[int | None, str]]]]:
    """(file, added lines) for each changed file. Removed and context lines are not scanned."""
    if not diffs.looks_like_diff(diff):
        name = changed_files[0] if len(changed_files) == 1 else "multiple"
        return [(name, [(None, line) for line in diff.split("\n")])]
    return [(c.path, list(c.added)) for c in diffs.parse(diff)]


def run_preflight(diff: str, changed_files: list[str], pr_title: str = "", pr_body: str = "") -> list[SecurityFinding]:
    findings: list[SecurityFinding] = []
    seen: set[tuple[str, str, str]] = set()

    def report(rule_id, severity, file, line, evidence, remediation, reference):
        if (rule_id, file, evidence) in seen:
            return
        seen.add((rule_id, file, evidence))
        findings.append(SecurityFinding(
            rule_id=rule_id, severity=severity, file=f"{file}:{line}" if line else file,
            evidence=evidence, remediation=remediation, reference=reference,
        ))

    try:
        sources = _added_text(diff, changed_files)
        sources.append(("PR description", [(None, f"{pr_title}\n{pr_body}")]))

        for file, lines in sources:
            text = "\n".join(t for _, t in lines)

            def line_at(offset: int) -> int | None:
                return lines[text.count("\n", 0, offset)][0] if len(lines) > 1 or file != "PR description" else None

            rotate = "Remove the secret and rotate it immediately."
            for pattern, desc, ref in SECRET_PATTERNS:
                m = re.search(pattern, text)
                if m:
                    report("secret_exposure", "critical", file, line_at(m.start()), f"Redacted secret match found: {desc}", rotate, ref)
            for pattern, desc, ref in GENERIC_SECRET_PATTERNS:
                # Check every match: a placeholder must not hide a real secret after it.
                for m in re.finditer(pattern, text):
                    if m.group(1).strip().lower() not in PLACEHOLDER_VALUES:
                        # Tests are full of made-up passwords; real key formats above stay critical anywhere.
                        report("secret_exposure", "warning" if _is_test(file) else "critical", file,
                               line_at(m.start()), f"Redacted secret match found: {desc}", rotate, ref)
                        break
            for pattern, desc, ref in PROMPT_INJECTION_PATTERNS:
                m = re.search(pattern, text)
                if m:
                    report("prompt_injection", "warning", file, line_at(m.start()), desc, "Review inputs for prompt injection attempts.", ref)
            if file == "PR description":
                continue
            for rule_id, severity, remediation, patterns in RULES:
                if rule_id.startswith("cicd_") and file.endswith(CODE_SUFFIXES):
                    continue
                for pattern, desc, ref in patterns:
                    m = re.search(pattern, text)
                    if m:
                        report(rule_id, severity, file, line_at(m.start()), desc, remediation, ref)
            if not file.endswith(CODE_SUFFIXES):
                trigger = text.find("pull_request_target")
                if trigger != -1 and text.find("checkout", trigger) != -1:
                    report("cicd_hardening_critical", "critical", file, line_at(trigger), "pull_request_target with checkout",
                           "Do not check out untrusted code in a privileged workflow.", _PWN)
    except Exception:
        logger.exception("Preflight scan crashed")
        findings.append(SecurityFinding(
            rule_id="preflight_crash",
            severity="warning",
            file="unknown",
            evidence="Security preflight scanner encountered an exception.",
            remediation="Check the scanner logs for errors.",
        ))
    return findings


def apply_security_policy(score: int, findings: list[SecurityFinding]) -> tuple[int, bool]:
    penalty = min(MAX_SECURITY_PENALTY, sum(SECURITY_PENALTIES.get(f.severity, 0) for f in findings))
    return max(0, score - penalty), any(f.severity == "critical" for f in findings)
