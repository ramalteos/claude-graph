"""The pull request body the host writes: a `## Blocked on` section built from the task's state,
the coder's own text, the PRs it depends on, and the acceptance criteria as a checklist ticked
where qa verified them. Rendered from state on every publish and every qa verdict, so it never
goes stale and no box has to fix it."""

from __future__ import annotations

import re

_CHECK = re.compile(r"^(?P<name>.+?): (?P<bucket>fail|cancel|pending)\b")


def render_pr_body(
    coder_body: str,
    criteria: list[str],
    results: list[dict],
    ci_status: str,
    ci_summary: str,
    depends_on: list[str] | tuple[str, ...] = (),
) -> str:
    known = range(1, len(criteria) + 1)
    met = {r["n"]: r for r in results if r.get("met") and r.get("n") in known}
    unmet = {r["n"]: r for r in results if not r.get("met") and r.get("n") in known}
    parts = []
    blocked = _blockers(ci_status, ci_summary) + [
        f"criterion {n}: {r.get('evidence') or 'not met'}" for n, r in sorted(unmet.items())
    ]
    if blocked:
        parts.append("## Blocked on\n\n" + "\n".join(f"- {b}" for b in blocked))
    if coder_body.strip():
        parts.append(coder_body.strip())
    if depends_on:
        parts.append("## Depends on\n\n" + "\n".join(f"- {u}" for u in depends_on))
    if criteria:
        lines = []
        for n, text in enumerate(criteria, 1):
            r = met.get(n)
            why = f" ({r['evidence']})" if r and r.get("evidence") else ""
            lines.append(f"- [{'x' if r else ' '}] {n}. {text}{why}")
        parts.append("## Acceptance criteria\n\n" + "\n".join(lines))
    return "\n\n".join(parts)


def _blockers(ci_status: str, ci_summary: str) -> list[str]:
    found = []
    for line in (ci_summary or "").splitlines():
        m = _CHECK.match(line.strip())
        if m:
            running = m["bucket"] == "pending"
            found.append(f"CI `{m['name']}` {'is still running' if running else 'failed'}")
    if ci_status == "fail" and not found:
        found.append("CI failed")
    if ci_status == "timeout" and not any("still running" in f for f in found):
        found.append("CI is still running")
    if ci_status == "error":
        found.append("CI could not be read")
    return found
