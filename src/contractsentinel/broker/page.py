"""The broker's read-only HTML page: plain server-rendered HTML, no scripts, no external assets.

Every value that comes from a contract, a version or a verification result goes through
:func:`_esc`; :data:`HEADERS` adds a Content-Security-Policy as a second line of defence.
"""

from __future__ import annotations

import html
from typing import Any

from .. import __version__

__all__ = ["HEADERS", "render_page"]

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_STYLE = """
body{font:15px/1.45 system-ui,sans-serif;margin:2rem auto;max-width:76rem;padding:0 1rem;color:#1c2430;background:#fff}
h1{font-size:1.5rem;margin:0}h2{font-size:1.15rem;margin:2.2rem 0 .3rem}h3{font-size:1rem;margin:1.6rem 0 .4rem}
.muted{color:#5a6675}.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%}
th,td{border-bottom:1px solid #dde2e8;padding:.45rem .7rem .45rem 0;text-align:left;vertical-align:top}
th{font-size:.82rem;color:#5a6675;font-weight:600}td{overflow-wrap:anywhere}
.nowrap{white-space:nowrap}.reason{min-width:16rem}
.tag{display:inline-block;border:1px solid #9aa5b1;border-radius:.6rem;padding:0 .45rem;font-size:.8rem}
.ok{color:#14682f}.bad{color:#a81c1c}.ok,.bad{font-weight:600}
"""


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _when(value: str | None) -> str:
    """``2026-01-15T09:30:00+00:00`` -> ``2026-01-15 09:30 UTC`` (the store always writes UTC)."""
    return _esc(value[:16].replace("T", " ") + " UTC") if value else "—"


def _version(version: str | None, environments: list[str]) -> str:
    tags = "".join(f' <span class="tag">in {_esc(env)}</span>' for env in environments)
    return f"{_esc(version)}{tags}"


def _table(headings: list[str], rows: list[str], empty: str) -> str:
    head = "".join(f"<th>{h}</th>" for h in headings)
    body = "".join(rows) or f'<tr><td colspan="{len(headings)}" class="muted">{empty}</td></tr>'
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _result(row: dict[str, Any]) -> str:
    if row["success"] is None:
        return '<span class="muted">not verified</span>'
    if row["success"]:
        return '<span class="ok">✔ passed</span>'
    never = '<br><span class="muted">never passed yet</span>' if row["pending"] else ""
    return f'<span class="bad">✘ failed</span>{never}'


def _pair(pair: dict[str, Any]) -> str:
    rows = []
    for row in pair["rows"]:
        versions = "<br>".join(
            _version(v["version"], v["deployed"]) + (f' <span class="muted">{_esc(v["branch"])}</span>' if v["branch"] else "")
            for v in row["consumer_versions"]
        )
        if row["more_versions"]:
            versions += f'<br><span class="muted">and {row["more_versions"]} more with the same contract</span>'
        provider = _version(row["provider_version"], row["provider_deployed"]) if row["provider_version"] else "—"
        rows.append(
            f"<tr><td>{versions}</td><td>{provider}</td><td class=\"nowrap\">{_result(row)}</td>"
            f"<td class=\"nowrap\">{_when(row['verified_at'])}</td><td class=\"reason\">{_esc(row['reason'])}</td>"
            f"<td class=\"nowrap\"><code>{_esc(row['content_hash'][:12])}</code></td></tr>"
        )
    hidden = f'<p class="muted">{pair["hidden"]} older results are not shown.</p>' if pair["hidden"] else ""
    consumer, provider = _esc(pair["consumer"]), _esc(pair["provider"])
    headings = [f"{consumer} version", f"{provider} version", "Latest result", "Verified", "Reason", "Contract"]
    return f"<section><h3>{consumer} → {provider}</h3>{_table(headings, rows, '')}{hidden}</section>"


def render_page(pacticipants: list[dict[str, Any]], pairs: list[dict[str, Any]], deployments: list[dict[str, Any]]) -> str:
    """The whole page, from ``BrokerStore.pacticipants()``, ``.pairs()`` and ``.deployments()``."""
    deployed = [
        f"<tr><td>{_esc(d['environment'])}</td><td>{_esc(d['pacticipant'])}</td><td>{_esc(d['version'])}</td>"
        f"<td class=\"nowrap\">{_when(d['deployed_at'])}</td></tr>"
        for d in deployments
    ]
    applications = [
        f"<tr><td>{_esc(p['name'])}</td><td>{_esc(', '.join(p['roles']))}</td><td>{_esc(p['latest_version'])}</td>"
        f"<td>{len(p['versions'])}</td></tr>"
        for p in pacticipants
    ]
    contracts = "".join(_pair(pair) for pair in pairs) or '<p class="muted">no contracts yet</p>'
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>ContractSentinel broker</title><style>{_STYLE}</style></head><body>"
        f'<h1>ContractSentinel broker</h1><p class="muted">version {_esc(__version__)}, read only</p>'
        f"<h2>Contracts and verification results</h2>{contracts}"
        "<h2>Deployed now</h2>"
        f"{_table(['Environment', 'Application', 'Version', 'Since'], deployed, 'no deployments recorded yet')}"
        "<h2>Applications</h2>"
        f"{_table(['Name', 'Role', 'Latest version', 'Versions'], applications, 'nothing published yet')}"
        "</body></html>"
    )
