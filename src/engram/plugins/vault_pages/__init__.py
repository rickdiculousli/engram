"""A vault's session pages (docs/summaries.md, "A vault's sessions"), the hourly run's last step for a vault whose
summaries are on, and their line in health."""
from engram.plugin import Plugin
from engram.plugins.vault_pages import vaultpages
from engram.sources import vault


def read(d: str, dom, ok: bool):
    if dom.summaries and vault.is_vault(dom.repo):  # a vault's pages, from what was just read
        vaultpages.run(d, ok=ok)


def area_health(d: str, dom) -> list[tuple[str, bool]]:
    if not (vault.is_vault(dom.repo) and dom.summaries):  # its sessions remembered, and shown where it says
        return []
    r = vaultpages.last_runs().get(d)
    return [(f"{d}: its sessions are summarized; last hourly run " + (
        "never" if not r else f"{r['at']} " + ("ok" if r["ok"] else f"failed: {r['error']}")
        + (f"; its pages aren't written: {r['refused']}" if r["refused"] else
           f"; {r['pages']} pages in {dom.show_in}" if dom.show_in else "")
        + (f"; left alone, not at their own name: {', '.join(r['others'][:5])}" if r["others"] else "")),
        bool(r and (not r["ok"] or r["refused"])))]


PLUGIN = Plugin("vault pages", {"read": read, "area_health": area_health})
