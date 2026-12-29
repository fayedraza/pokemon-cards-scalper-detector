"""Command-line entry point: `scalp`.

Every command runs through the same ToolRuntime the Claude agent uses (with
source="cli"), so the plain CLI and the agent share fetching, scoring,
override replay and stats. Only `scalp agent` needs ANTHROPIC_API_KEY;
TCGdex is keyless.

Exit codes: 0 ok, 1 data/config problem, 2 bad argument or unknown set/card,
3 TCGdex unreachable.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Optional, TypeVar

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from scalp_agent.agent.settings import AgentConfigError, AgentSettings
from scalp_agent.agent.tools import RubricLoadError, ToolError, ToolRuntime, card_view
from scalp_agent.batches import BatchNotFoundError
from scalp_agent.envfile import load_env_file
from scalp_agent.overrides import OverrideError, OverrideLogError, load_effective_batch
from scalp_agent.overrides.log import REASON_CODES
from scalp_agent.stats import EmptyBatchError
from scalp_agent.storage import validate_set_id
from scalp_agent.tcgdex import TCGdexError, TCGdexNotFound, TCGdexUnavailable

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_UNREACHABLE = 3

# Cosmetic colour bands for the effective score column (not part of the rubric).
HIGH_RISK = 70
MEDIUM_RISK = 40

_DOMAIN_ERRORS: tuple[type[BaseException], ...] = (
    TCGdexError,
    BatchNotFoundError,
    OverrideError,
    OverrideLogError,
    EmptyBatchError,
    RubricLoadError,
    ValueError,
    OSError,
)

T = TypeVar("T")

app = typer.Typer(
    name="scalp",
    help="Scalpability Risk scoring for TCGdex sets, with owner overrides.",
    no_args_is_help=True,
    add_completion=False,
)


# --------------------------------------------------------------------------- state

@dataclass
class State:
    settings: AgentSettings
    out: Console
    err: Console
    verbose: bool = False
    _runtime: ToolRuntime | None = field(default=None, repr=False)

    @property
    def runtime(self) -> ToolRuntime:
        if self._runtime is None:
            self._runtime = ToolRuntime(self.settings, source="cli")
        return self._runtime


def _state(ctx: typer.Context) -> State:
    state = ctx.obj
    if not isinstance(state, State):  # pragma: no cover - callback always sets it
        raise typer.Exit(EXIT_ERROR)
    return state


def exit_code_for(exc: BaseException) -> int:
    """Map an error (or the domain error it wraps via __cause__) to an exit code.

    Usage errors are checked before OSError because BatchNotFoundError is a
    FileNotFoundError; EmptyBatchError is checked before the bare ValueError.
    """
    chain: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and all(cur is not seen for seen in chain):
        chain.append(cur)
        cur = cur.__cause__
    if any(isinstance(e, TCGdexUnavailable) for e in chain):
        return EXIT_UNREACHABLE
    for e in chain:
        if isinstance(e, (TCGdexNotFound, BatchNotFoundError, OverrideError)):
            return EXIT_USAGE
        if isinstance(e, (RubricLoadError, OverrideLogError, EmptyBatchError, TCGdexError, OSError)):
            return EXIT_ERROR
        if isinstance(e, ValueError):
            return EXIT_USAGE
    if isinstance(exc, ToolError):
        return EXIT_USAGE  # invalid input, unknown tool, etc.
    return EXIT_ERROR


def _fail(state: State, message: str, code: int) -> None:
    state.err.print(f"[red]error:[/red] {escape(message)}")
    raise typer.Exit(code)


def _run(state: State, fn: Callable[[], T]) -> T:
    try:
        return fn()
    except ToolError as exc:
        _fail(state, str(exc), exit_code_for(exc))
    except BatchNotFoundError as exc:
        _fail(state, f"{exc}. Run `scalp score SET_ID` first.", EXIT_USAGE)
    except _DOMAIN_ERRORS as exc:
        if state.verbose:
            logging.getLogger(__name__).exception("command failed")
        _fail(state, str(exc), exit_code_for(exc))
    raise AssertionError("unreachable")  # pragma: no cover


def _card_id(set_id: str, card_id: str) -> str:
    """Accept '161' as shorthand for 'sv08.5-161'."""
    card_id = card_id.strip()
    if "-" not in card_id and not card_id.startswith(f"{set_id}-"):
        return f"{set_id}-{card_id}"
    return card_id


def _emit_json(data: Any) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _score_style(score: int | None) -> str:
    if score is None:
        return ""
    if score >= HIGH_RISK:
        return "bold red"
    if score >= MEDIUM_RISK:
        return "yellow"
    return "green"


# --------------------------------------------------------------------------- printers

def _extreme_text(e: dict[str, Any]) -> str:
    ids = ", ".join(
        f"{c['card_id']}" + (f" ({c['name']})" if c.get("name") else "") for c in e.get("cards", [])
    )
    extra = e.get("tied_count", 0) - len(e.get("cards", []))
    if extra > 0:
        ids += f" (+{extra} more)"
    return ids


def _print_stats(out: Console, stats: dict[str, Any], title: str = "Batch risk") -> None:
    out.print(f"\n[bold]{escape(title)}[/bold]  cards: {stats['count']}  overridden: {stats['overridden_count']}")
    lo, hi = stats["lowest"], stats["highest"]
    out.print(f"  Highest  [{_score_style(hi['score'])}]{hi['score']:>3}[/]  {escape(_extreme_text(hi))}")
    out.print(f"  Lowest   [{_score_style(lo['score'])}]{lo['score']:>3}[/]  {escape(_extreme_text(lo))}")
    out.print(f"  Average  {stats['average']}")


def _print_warnings(state: State, warnings: list[str], failed: list[str] | None = None,
                    unknown_labels: list[str] | None = None) -> None:
    for w in warnings or []:
        state.err.print(f"[yellow]warning:[/yellow] {escape(str(w))}")
    if failed:
        state.err.print(
            f"[yellow]warning:[/yellow] {len(failed)} card lookup(s) failed and are excluded from the stats: "
            f"{escape(', '.join(failed))}"
        )
    if unknown_labels:
        state.err.print(
            "[yellow]warning:[/yellow] unknown rarity labels (scored with the 'unknown' tier; add them to "
            f"config/scalpability_rubric.toml): {escape(', '.join(unknown_labels))}"
        )


def _cards_table(rows: list[dict[str, Any]], title: str) -> Table:
    table = Table(title=title, show_lines=False)
    for col, justify in (("Card", "left"), ("Name", "left"), ("Rarity", "left"), ("Tier", "left"),
                         ("Rubric", "right"), ("Override", "right"), ("Effective", "right"), ("Flags", "left")):
        table.add_column(col, justify=justify)  # type: ignore[arg-type]
    for r in rows:
        eff = r["effective_score"]
        table.add_row(
            escape(r["card_id"]),
            escape(r["name"] or ""),
            escape(r["rarity"] or "-"),
            escape(r["tier"]),
            str(r["rubric_score"]),
            "" if r["override_score"] is None else str(r["override_score"]),
            f"[{_score_style(eff)}]{eff}[/]",
            escape(", ".join(r["flags"])),
        )
    return table


def _print_change(state: State, out: dict[str, Any]) -> None:
    ev = out["logged"]
    name = f" ({ev['card_name']})" if ev.get("card_name") else ""
    if ev["action"] == "override":
        state.out.print(
            f"Logged override for [bold]{escape(ev['card_id'])}[/bold]{escape(name)}: effective "
            f"{ev['previous_effective_score']} -> [bold]{ev['override_score']}[/bold] "
            f"(rubric {ev['rubric_score']}, {escape(str(ev['reason_code']))})"
        )
    else:
        state.out.print(
            f"Reverted override on [bold]{escape(ev['card_id'])}[/bold]{escape(name)}: effective "
            f"{ev['previous_effective_score']} -> rubric score [bold]{ev['rubric_score']}[/bold]"
        )
    state.out.print(f"Reason: {escape(ev['reason'])}")

    before, after = out.get("stats_before") or {}, out.get("stats_after") or {}
    table = Table(title="Batch stats recalculated")
    table.add_column("Metric")
    table.add_column("Before", justify="right")
    table.add_column("After", justify="right")
    for key in ("count", "lowest", "highest", "average"):
        table.add_row(key, str(before.get(key, "-")), str(after.get(key, "-")))
    state.out.print(table)
    detail = out.get("stats_after_detail")
    if detail:
        state.out.print(f"  Highest now: {escape(_extreme_text(detail['highest']))}")
        state.out.print(f"  Lowest now:  {escape(_extreme_text(detail['lowest']))}")
    _print_warnings(state, out.get("warnings", []))


# --------------------------------------------------------------------------- callback

@app.callback()
def main(
    ctx: typer.Context,
    settings_path: Annotated[
        Optional[Path], typer.Option("--settings", help="Settings TOML (default config/settings.toml or $SCALP_SETTINGS).")
    ] = None,
    env_file: Annotated[
        Optional[Path], typer.Option("--env-file", help="Env file to load first (default .env if present).")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    err = Console(stderr=True)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        load_env_file(env_file if env_file is not None else Path(".env"), required=env_file is not None)
    except (OSError, ValueError) as exc:
        err.print(f"[red]error:[/red] {escape(str(exc))}")
        raise typer.Exit(EXIT_USAGE)
    try:
        settings = AgentSettings.load(settings_path)
    except AgentConfigError as exc:
        err.print(f"[red]error:[/red] {escape(str(exc))}")
        raise typer.Exit(EXIT_USAGE)
    ctx.obj = State(settings=settings, out=Console(), err=err, verbose=verbose)


# --------------------------------------------------------------------------- commands

@app.command("sets")
def sets_cmd(
    ctx: typer.Context,
    search: Annotated[Optional[str], typer.Option("--search", "-s", help="Match set id or name.")] = None,
    include_pocket: Annotated[bool, typer.Option("--include-pocket", help="Include TCG Pocket sets.")] = False,
) -> None:
    """List TCGdex sets (id, name, card counts)."""
    st = _state(ctx)
    out = _run(st, lambda: st.runtime.call("list_sets", {"search": search, "include_pocket": include_pocket}))
    table = Table(title=f"TCGdex sets ({out['matching']} matching)")
    table.add_column("Set id")
    table.add_column("Name")
    table.add_column("Official", justify="right")
    table.add_column("Total", justify="right")
    for s in out["sets"]:
        table.add_row(escape(s["id"]), escape(s["name"]),
                      "" if s["official"] is None else str(s["official"]),
                      "" if s["total"] is None else str(s["total"]))
    st.out.print(table)
    if out["truncated"]:
        st.out.print(f"(showing {len(out['sets'])}; narrow with --search)")


@app.command()
def score(
    ctx: typer.Context,
    set_id: Annotated[str, typer.Argument(help="TCGdex set id, e.g. sv08.5")],
    top: Annotated[Optional[int], typer.Option("--top", "-n", min=1, help="Show only the N riskiest cards.")] = None,
    min_score: Annotated[
        Optional[int], typer.Option("--min-score", min=0, max=100, help="Hide cards below this effective score.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the whole batch as JSON.")] = False,
    refresh: Annotated[bool, typer.Option("--refresh", help="Bypass the local card cache.")] = False,
) -> None:
    """Fetch and score every card in a set, save the batch and apply your overrides."""
    st = _state(ctx)
    sid = set_id.strip()

    def fetch() -> dict[str, Any]:
        return st.runtime.call("score_set", {"set_id": sid, "refresh": refresh})

    if as_json:
        summary = _run(st, fetch)
    else:
        with st.err.status(f"Fetching and scoring every card in {sid} from TCGdex..."):
            summary = _run(st, fetch)
    rep = _run(st, lambda: load_effective_batch(st.settings.data_dir, validate_set_id(sid), st.runtime.store))
    batch = rep.batch

    if as_json:
        _emit_json(batch.model_dump(mode="json"))
        return

    rows = [card_view(s) for s in sorted(batch.scores, key=lambda s: (-s.effective_score, s.card_id))]
    if min_score is not None:
        rows = [r for r in rows if r["effective_score"] >= min_score]
    shown = rows[:top] if top else rows
    title = f"{summary['set_name']} ({summary['set_id']}), batch {summary['batch_id']}"
    st.out.print(_cards_table(shown, title))
    if len(shown) < len(batch.scores):
        st.out.print(f"(showing {len(shown)} of {len(batch.scores)} cards)")
    st.out.print(f"Rubric {escape(str(summary['rubric_version']))} ({summary['rubric_hash']})")
    _print_stats(st.out, summary["stats"])
    _print_warnings(st, summary.get("warnings", []), summary.get("failed_card_ids"),
                    summary.get("unknown_rarity_labels"))


@app.command()
def explain(
    ctx: typer.Context,
    set_id: Annotated[str, typer.Argument(help="TCGdex set id")],
    card_id: Annotated[str, typer.Argument(help="Card id, e.g. sv08.5-161 or just 161")],
) -> None:
    """Show why one card got its score (from the latest saved batch)."""
    st = _state(ctx)
    sid = set_id.strip()
    cid = _card_id(sid, card_id)
    out = _run(st, lambda: st.runtime.call("get_card_scores", {
        "set_id": sid, "card_ids": [cid], "limit": 1, "include_components": True}))
    if not out["cards"]:
        _fail(st, f"card {cid} is not in the latest batch of {sid}", EXIT_USAGE)
    c = out["cards"][0]
    st.out.print(f"[bold]{escape(c['card_id'])}[/bold] {escape(c['name'] or '')}  "
                 f"rarity: {escape(c['rarity'] or '-')}  tier: {escape(c['tier'])}")
    table = Table(title="Score components")
    table.add_column("Component")
    table.add_column("Points", justify="right")
    table.add_column("Why")
    for comp in c.get("components", []):
        pts = comp["points"]
        table.add_row(escape(comp["key"]), f"{pts:+d}", escape(comp["detail"]))
    st.out.print(table)
    st.out.print(f"Rubric score: {c['rubric_score']}")
    if c["override_score"] is not None:
        st.out.print(f"Override:     {c['override_score']}  ({escape(c.get('override_reason') or '')})")
    eff = c["effective_score"]
    st.out.print(f"Effective:    [{_score_style(eff)}]{eff}[/]")
    if c["flags"]:
        st.out.print(f"Flags:        {escape(', '.join(c['flags']))}")


@app.command()
def override(
    ctx: typer.Context,
    set_id: Annotated[str, typer.Argument(help="TCGdex set id")],
    card_id: Annotated[str, typer.Argument(help="Card id, e.g. mep-023 or just 023")],
    new_score: Annotated[int, typer.Option("--score", min=0, max=100, help="Your score, 0-100.")],
    reason_code: Annotated[str, typer.Option("--reason-code", help=f"One of: {', '.join(REASON_CODES)}")],
    reason: Annotated[str, typer.Option("--reason", help="Why (free text, logged verbatim).")],
) -> None:
    """Refute a card's score with your own, log the reason and recalculate the stats."""
    st = _state(ctx)
    code = reason_code.strip().lower()
    if code not in REASON_CODES:
        _fail(st, f"--reason-code must be one of: {', '.join(REASON_CODES)}", EXIT_USAGE)
    sid = set_id.strip()
    out = _run(st, lambda: st.runtime.call("apply_override", {
        "set_id": sid, "card_id": _card_id(sid, card_id), "override_score": new_score,
        "reason_code": code, "reason": reason}))
    _print_change(st, out)


@app.command()
def revert(
    ctx: typer.Context,
    set_id: Annotated[str, typer.Argument(help="TCGdex set id")],
    card_id: Annotated[str, typer.Argument(help="Card id")],
    reason: Annotated[str, typer.Option("--reason", help="Why the override is being removed.")],
    reason_code: Annotated[Optional[str], typer.Option("--reason-code", help="Optional reason code.")] = None,
) -> None:
    """Remove a card's active override so its rubric score applies again."""
    st = _state(ctx)
    code = reason_code.strip().lower() if reason_code else None
    if code is not None and code not in REASON_CODES:
        _fail(st, f"--reason-code must be one of: {', '.join(REASON_CODES)}", EXIT_USAGE)
    sid = set_id.strip()
    args: dict[str, Any] = {"set_id": sid, "card_id": _card_id(sid, card_id), "reason": reason}
    if code is not None:
        args["reason_code"] = code
    out = _run(st, lambda: st.runtime.call("revert_override", args))
    _print_change(st, out)


@app.command()
def stats(
    ctx: typer.Context,
    set_id: Annotated[str, typer.Argument(help="TCGdex set id")],
    as_json: Annotated[bool, typer.Option("--json", help="Print as JSON.")] = False,
) -> None:
    """Show the lowest, highest and average risk of the latest batch (overrides applied)."""
    st = _state(ctx)
    out = _run(st, lambda: st.runtime.call("get_batch_stats", {"set_id": set_id.strip()}))
    if as_json:
        _emit_json(out)
        return
    _print_stats(st.out, out["stats"], title=f"{out['set_name']} ({out['set_id']}), batch {out['batch_id']}")
    _print_warnings(st, out.get("warnings", []), out.get("failed_card_ids"))


@app.command("log")
def log_cmd(
    ctx: typer.Context,
    set_id: Annotated[str, typer.Argument(help="TCGdex set id")],
    card: Annotated[Optional[str], typer.Option("--card", help="Only this card.")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, max=100, help="Most recent events.")] = 50,
    as_json: Annotated[bool, typer.Option("--json", help="Print as JSON.")] = False,
) -> None:
    """Show the override history for a set."""
    st = _state(ctx)
    sid = set_id.strip()
    args: dict[str, Any] = {"set_id": sid, "limit": limit}
    if card:
        args["card_id"] = _card_id(sid, card)
    out = _run(st, lambda: st.runtime.call("get_override_log", args))
    if as_json:
        _emit_json(out)
        return
    table = Table(title=f"Override log for {sid} ({out['total_events']} events)")
    for col in ("When (UTC)", "Action", "Card", "Rubric", "Prev", "Override", "Code", "Reason", "Source"):
        table.add_column(col)
    for e in out["events"]:
        table.add_row(
            escape(str(e["timestamp"])), e["action"], escape(e["card_id"]), str(e["rubric_score"]),
            str(e["previous_effective_score"]), "" if e["override_score"] is None else str(e["override_score"]),
            escape(str(e["reason_code"] or "")), escape(e["reason"]), escape(str(e["source"])),
        )
    st.out.print(table)
    active = out.get("active_overrides") or {}
    if active:
        st.out.print("Active overrides: " + escape(", ".join(f"{k}={v}" for k, v in active.items())))
    else:
        st.out.print("No active overrides.")


@app.command()
def agent(
    ctx: typer.Context,
    set_id: Annotated[Optional[str], typer.Argument(help="Optional set to score first.")] = None,
) -> None:
    """Interactive Claude session (needs ANTHROPIC_API_KEY)."""
    from scalp_agent.agent.loop import run_interactive

    st = _state(ctx)
    raise typer.Exit(run_interactive(set_id, settings=st.settings))


if __name__ == "__main__":  # pragma: no cover
    app()
