---
name: secure-code-review
description: Security review of an Akesis diff or module — access control, tenant isolation, GitHub/Slack auth, tokens, SQL, SSRF, replay, races, logging. Use before opening or approving a PR that touches src/, alembic/ or web/src/api.
model: opus
effort: high
---

# Secure code review

Review the real diff (`git diff origin/main...HEAD`), then read each touched function in full.
Report findings only with evidence: file:line, the exploit path, and a test that would prove it.

## Run the automated layer first (fast, local)

```bash
docker run --rm -v "$PWD":/src:ro -w /src semgrep/semgrep:1.188.0 \
  semgrep scan --metrics=off --config .semgrep/akesis.yml --error
uv run pytest -q tests/unit/test_remediation_entry_points.py tests/unit/test_read_api_security.py
```

Scanner silence is not a pass. Continue with the manual checks.

## Akesis invariants (each is a blocking finding if broken)

1. `require_verified_provenance()` stays a docstring plus one unconditional raise; nothing catches,
   replaces or routes around it (ADR-0010). The census test lists every remediation entry point.
2. Tenant reads go through `Scope` / `tenancy.authorize()` and filter by `WorkspaceScope`.
   Non-members get 404, insufficient role 403. No `workspace_id` from a body, query or webhook payload.
3. **Pending:** ADR-0013 is accepted but not yet implemented, so apply this only to code that adds
   it. Installation ownership for history comes from the immutable installation-link generation, not
   the mutable `github_installations` row. Today tenancy follows `github_installations` per
   ADR-0012, which is not a finding.
4. Installation tokens are minted only inside the approved GitHub boundary, with the narrowest
   permissions and repositories. Pending ADR-0013: GitHub calls bound to an installation also
   re-check its generation.
5. State-changing routes keep `require_csrf` (`X-Akesis-CSRF: 1`, foreign Origin rejected).
6. Webhooks: HMAC over raw bytes with constant-time compare; Slack 5-minute replay window;
   deliveries de-duplicated by delivery id.
7. No secret, token, cookie, signed URL, payload or private key in logs, errors, API responses
   or CI artifacts. Responses use explicit allow-listed models.
8. Never automatic merge or deploy; every fix is an approval-gated PR.

## Generic checklist (apply where the diff touches it)

OWASP Top 10 / API Top 10: broken object-level authorization (every id in a path re-checked
against scope), mass assignment (Pydantic models with explicit fields), SQL built from strings
(must be bound params), SSRF (log download hosts: HTTPS, allow-listed, public IPs only, no redirects),
XSS in `web/` (`dangerouslySetInnerHTML`, unescaped markdown), CSRF, session fixation and expiry,
crypto (Fernet/HMAC/PyJWT usage, no custom crypto, `secrets` for randomness), unsafe deserialization
(`pickle`, `yaml.load`, `eval`), archive extraction limits, TOCTOU and replay (check-then-act
without a lock or unique constraint), error-message disclosure.

## Output

Table: severity (critical/high/medium/low), file:line, issue, exploit path, evidence, fix, test.
Severity policy: `docs/engineering/secure-development-lifecycle.md`. No findings → say what was
checked and what was not.
