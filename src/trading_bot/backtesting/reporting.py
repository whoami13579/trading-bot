"""Versioned reports, exact Decimal JSON/CSV and a standalone interactive equity chart."""

from dataclasses import asdict
from datetime import datetime, timezone
import csv
import html as html_text
import json
import textwrap
import uuid
from .cache import safe_directory
from .models import dec, json_value


TIMEFRAME_LABELS = {
    "MINUTE": "1m",
    "MINUTE_5": "5m",
    "MINUTE_15": "15m",
    "MINUTE_30": "30m",
    "HOUR": "1H",
    "HOUR_2": "2H",
    "HOUR_4": "4H",
    "DAY": "1D",
}
ENVIRONMENT = "DEMO (simulated only)"


def build_report(
    result,
    stats,
    dataset,
    *,
    adapter,
    strategy,
    execution,
    data_source,
    holdouts=(),
    reproducibility=None,
):
    """One report contract for every strategy and execution model.

    Pre-existing HMA keys and meanings are unchanged; later keys are additive.
    """
    ledger = result.ledger
    unmodeled = execution.unmodeled(dataset)
    pnl = execution.pnl(result)
    modeled = pnl["modeled_costs"]
    report = {
        "schema_version": 1,
        "strategy": result.strategy,
    }
    if adapter.key == "hma":  # Original HMA report keys, retained for compatibility.
        report["hma_period"] = strategy.period
        report["direction"] = strategy.direction
    report.update(
        {
            "symbol": dataset.symbol,
            "source": dataset.source,
            "timeframe": dataset.timeframe,
            "performance_start": result.start,
            "performance_end": result.end,
            "historical_days": (result.end - result.start).total_seconds() / 86400,
            "candles": result.candles,
            "configuration": execution.configuration(),
            "data": dataset.metadata,
            "statistics": stats,
            "open_positions": execution.open_positions(result),
            "trades": [asdict(t) for t in ledger.trades],
            "rejected_entries": ledger.rejections,
            "equity_curve": result.equity_curve,
            "decisions": result.decisions,
            "execution": execution.description,
            "unmodeled_costs": unmodeled,
            "total_cost_estimate": None if unmodeled else modeled,
            "assumptions": execution.assumptions(),
            # Additive, strategy-neutral fields.
            "strategy_key": adapter.key,
            "strategy_description": adapter.describe(strategy),
            "parameters": adapter.values(strategy),
            "signal_price": adapter.signal_price,
            "environment": ENVIRONMENT,
            "data_source": data_source,
            "quote_basis": execution.spread_basis(dataset),
            "execution_model": execution.name,
            "execution_policy": asdict(execution.policy),
            "assumed_costs": execution.assumed(dataset),
            "summary": {
                # See engine.pnl_decomposition for the exact definitions.
                "gross_pnl": pnl["gross_pnl"],
                "realized_gross_pnl": pnl["realized_gross_pnl"],
                "unrealized_gross_pnl": pnl["unrealized_gross_pnl"],
                "net_pnl": stats["net_pnl"],
                "realized_cash_pnl": stats["realized_pnl"],
                "unrealized_pnl": stats["unrealized_pnl"],
                "modeled_costs": modeled,
                "open_entry_spread_and_slippage": pnl["open_entry_spread_and_slippage"],
                "open_valuation_spread": pnl["open_valuation_spread"],
                "modeled_cash_costs": ledger.costs,
                "embedded_spread": ledger.embedded_spread,
                "embedded_slippage": ledger.embedded_slippage,
                "last_candle_end": result.last_candle.end if result.last_candle else None,
            },
            "trade_details": result.trade_records,
            "holdout_overlap": list(holdouts),
            "reproducibility": reproducibility or {},
            "notes": execution.notes(dataset),
        }
    )
    if adapter.online_differences:
        # How the online strategy's candles, orders or limits differ from this run.
        # Present only for strategies that declare differences; not hashed.
        report["online_differences"] = list(adapter.online_differences)
    report.update(execution.extras(result))  # Model-specific, additive sections.
    return report


def _columns(base, rows):
    """Fixed leading columns, then any additional keys in first-seen order."""
    names = list(base)
    for row in rows:
        names += [key for key in row if key not in names]
    return names


def save_report(report, root):
    root = safe_directory(root)
    destination = root / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "report.json").write_text(
        json.dumps(report, default=json_value, indent=2, allow_nan=False) + "\n"
    )
    fields = [
        "entry_timestamp",
        "exit_timestamp",
        "direction",
        "size",
        "entry_price",
        "exit_price",
        "gross_pnl",
        "costs",
        "net_pnl",
        "balance_after_closing",
    ]
    details = report.get("trade_details") or []
    detail_fields = fields + [
        "entry_signal_time",
        "exit_signal_time",
        "boundary_exit",
        "midpoint_gross_pnl",
        "spread_cost",
        "slippage_cost",
        "financing_cost",
        "commission_cost",
        "total_cost",
    ]
    tables = [
        ("trades.csv", report["trades"], fields),
        ("trade_details.csv", details, _columns(detail_fields, details)),
        (
            "equity.csv",
            report["equity_curve"],
            _columns([
                "timestamp",
                "phase",
                "balance",
                "equity",
                "unrealized_pnl",
                "used_margin",
                "available_funds",
                "mark_price",
                "quote_timestamp",
            ], report["equity_curve"]),
        ),
    ]
    if "grid" in report:
        orders = report["grid"]["orders"]
        tables.append(("grid_orders.csv", orders, _columns([], orders)))
    for filename, rows, names in tables:
        with (destination / filename).open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=names)
            writer.writeheader()
            for row in rows:
                writer.writerow(
                    {
                        k: json_value(v) if hasattr(v, "isoformat") else v
                        for k, v in row.items()
                    }
                )
    points = [
        {"time": p["timestamp"].isoformat(), "equity": float(p["equity"])}
        for p in report["equity_curve"]
    ]
    html = """<!doctype html><html><meta charset="utf-8"><title>Backtest equity</title>
<style>body{font:16px system-ui;max-width:1100px;margin:40px auto;padding:0 20px;background:#101827;color:#e2e8f0}canvas{width:100%;height:420px;background:#172237}p{color:#b8c7d8}</style>
<h1>Historical simulated equity (USD)</h1>WARNINGS<p>Observed candle opens/closes; unknown costs remain unmodeled. Hover for values.</p><canvas id="chart"></canvas><p id="value"></p><script>
const data=POINTS, c=document.getElementById('chart'),ctx=c.getContext('2d'),out=document.getElementById('value');
function draw(){c.width=c.clientWidth*devicePixelRatio;c.height=420*devicePixelRatio;ctx.setTransform(devicePixelRatio,0,0,devicePixelRatio,0,0);let w=c.clientWidth,h=420;ctx.clearRect(0,0,w,h);let lo=data.reduce((v,p)=>Math.min(v,p.equity),Infinity),hi=data.reduce((v,p)=>Math.max(v,p.equity),-Infinity);if(hi===lo){hi+=1;lo-=1;}ctx.strokeStyle='#43d9ac';ctx.lineWidth=2;ctx.beginPath();data.forEach((p,i)=>{let x=55+i/Math.max(1,data.length-1)*(w-75),y=380-(p.equity-lo)/(hi-lo)*340;i?ctx.lineTo(x,y):ctx.moveTo(x,y)});ctx.stroke();ctx.fillStyle='#d1dce8';ctx.fillText(hi.toFixed(2),5,30);ctx.fillText(lo.toFixed(2),5,385);}
c.onmousemove=e=>{let i=Math.round((e.offsetX-55)/(c.clientWidth-75)*(data.length-1));i=Math.max(0,Math.min(data.length-1,i));out.textContent=data[i].time+' — $'+data[i].equity.toFixed(4);};window.onresize=draw;draw();
</script></html>""".replace("POINTS", json.dumps(points)).replace("WARNINGS", _html_warnings(report))
    (destination / "equity.html").write_text(html)
    return destination


def _html_warnings(report):
    differences = report.get("online_differences") or []
    if not differences:
        return ""
    items = "".join(f"<li>{html_text.escape(text)}</li>" for text in differences)
    return ('<div style="border:2px solid #f5a524;padding:4px 16px;margin:16px 0;color:#f8d28a">'
            "<strong>Online and backtest execution differ:</strong><ul>" + items + "</ul></div>")


def money(value):
    return f"${value:,.4f}"


def pct(value):
    return "unavailable" if value is None else f"{value:.4f}%"


def print_report_table(lines, note, warnings=()):
    """Common terminal layout; callers supply strategy-specific fields and notes."""
    print("========== BACKTEST REPORT ==========")
    if warnings:
        print("!!! ONLINE AND BACKTEST EXECUTION DIFFER; READ BEFORE USING THESE RESULTS:")
        for text in warnings:
            print(textwrap.fill(text, width=88, initial_indent="  - ", subsequent_indent="    "))
        print("-------------------------------------")
    for name, value in lines:
        print(f"{name + ':':24} {value}")
    print(note)
    print("=====================================")


def units(value):
    return format(dec(value).normalize(), "f")


def report_lines(report, path=None):
    """Standard fields in a fixed order, then model/data-specific details."""
    stats = report["statistics"]
    summary = report["summary"]
    data = report["data"]
    profit = stats["profit_factor"]
    factor = f"{profit:.4f}" if profit is not None else stats["profit_factor_status"]
    cached = "cached " if report["data_source"] == "snapshot" else ""
    timeframe = report["timeframe"]
    lines = [
        ("Strategy", report["strategy_description"]),
        ("Symbol", report["symbol"]),
        (
            "Size",
            f"{units(report['configuration']['size'])} EUR"
            + (" per grid level" if "grid" in report else ""),
        ),
        ("Environment", report["environment"]),
        ("Data source", f"{report['source']} ({cached}{report['quote_basis']})"),
        ("Timeframe", f"{timeframe} ({TIMEFRAME_LABELS.get(timeframe, timeframe)})"),
        ("Historical days", str(report["historical_days"])),
        (
            "Period",
            f"{report['performance_start'].isoformat()} to "
            f"{report['performance_end'].isoformat()} (UTC, end exclusive)",
        ),
        ("Candles", str(report["candles"])),
        ("Warm-up candles", str(data.get("warmup_candles", "unavailable"))),
        ("Initial balance", money(stats["initial_balance"])),
        ("Final balance", money(stats["final_balance"])),
        ("Final equity", money(stats["final_equity"])),
        ("Gross P&L", money(summary["gross_pnl"])),
        ("Net P&L", money(stats["net_pnl"])),
        ("Total return", pct(stats["total_return_pct"])),
        ("Total closed trades", str(stats["total_trades"])),
        ("Winning trades", str(stats["winning_trades"])),
        ("Losing trades", str(stats["losing_trades"])),
        ("Win rate", pct(stats["win_rate_pct"])),
        ("Profit factor", factor),
        (
            "Max drawdown",
            money(stats["max_drawdown"]) + " / " + pct(stats["max_drawdown_pct"]),
        ),
        ("Realized cash P&L", money(stats["realized_pnl"])),
        ("Unrealized P&L", money(stats["unrealized_pnl"])),
        ("Modeled costs", money(summary["modeled_costs"])),
        (
            "Unmodeled costs",
            ", ".join(report["unmodeled_costs"]) or "none of the supported assumptions",
        ),
        ("Assumed costs", "; ".join(report["assumed_costs"]) or "none"),
        ("Remaining positions", str(stats["remaining_positions"])),
        ("Available funds", money(stats["available_funds"])),
        # Model- and data-specific details.
        ("Execution model", report["execution_model"]),
    ]
    lines += [
        ("Realized gross P&L", money(summary["realized_gross_pnl"])),
        ("Unrealized gross P&L", money(summary["unrealized_gross_pnl"])),
        ("Open valuation spread", money(summary["open_valuation_spread"])),
    ]
    if summary["last_candle_end"] is not None:
        lines.append(("Last candle end", summary["last_candle_end"].isoformat()))
    if "missing_intervals" in data:  # Provider coverage audit.
        lines += [
            ("Missing target intervals", str(data["missing_intervals"])),
            ("Declared no-quote intervals", str(data["provider_no_quote_intervals"])),
            ("Unexplained intervals", str(data["unexplained_missing_intervals"])),
            ("Sparse source slots", str(data["missing_source_slots_in_existing_candles"])),
        ]
    if "missing_active_30m_bars" in data:  # Snapshot coverage audit.
        lines += [
            ("Missing 30m source bars", str(data["missing_active_30m_bars"])),
            ("Excluded aggregates", str(data["discarded_incomplete_aggregates"])),
            ("Unexpected gap events", str(data["unexpected_gap_events"])),
        ]
    if "boundary_exits" in stats:  # Research-window execution.
        lines += [
            ("Boundary exits", str(stats["boundary_exits"])),
            ("Cancelled gap entries", str(stats["cancelled_gap_entries"])),
            ("Gap holding events", str(stats["gap_holding_events"])),
            ("Exposure", pct(stats["exposure_pct"])),
        ]
    if "grid" in report:  # Fixed-grid execution.
        grid = report["grid"]
        inventory = grid["ending_inventory"]
        levels = grid["levels"]
        pending = inventory["pending_activation"]
        bounds = grid["bounds"]
        if bounds["mode"] == "automatic":
            basis = "midpoint" if bounds["basis"].startswith("midpoint") else "indicative"
            source = (
                f"automatic, {basis} low/high of last {bounds['lookback_candles']} "
                f"candles [{bounds['window_start'].isoformat()}, "
                f"{bounds['window_end'].isoformat()})"
            )
        else:
            source = "manual"
        lines += [
            ("Grid bounds", f"{bounds['lower']} to {bounds['upper']} ({source})"),
            ("EMA warm-up", f"{bounds['ema_warmup_candles']} candles"),
            (
                "Grid levels",
                f"{len(levels)} from {levels[0]} to {levels[-1]}, "
                f"{units(grid['level_size'])} EUR/level, max {units(grid['max_position'])} EUR",
            ),
            ("Grid activations", str(stats["grid_activations"])),
            ("Direction changes", str(stats["direction_changes"])),
            ("Grid exits", str(stats["grid_exits"])),
            ("Flatten exits", str(stats["flatten_exits"])),
            (
                "Orders",
                f"{stats['orders_placed']} placed, {stats['orders_filled']} filled, "
                f"{stats['orders_cancelled']} cancelled, {stats['orders_rejected']} rejected",
            ),
            ("Trading costs", money(stats["trading_costs"])),
            (
                "Peak exposure",
                f"{units(stats['peak_open_units'])} EUR in {stats['peak_open_lots']} lots "
                f"({money(stats['peak_open_notional_usd'])} notional); committed "
                f"{units(stats['peak_committed_units'])} EUR",
            ),
            (
                "Ending inventory",
                f"{stats['open_lots']} lots, {units(inventory['open_units'])} EUR "
                f"{inventory['direction'] or 'no active grid'}; "
                f"{stats['working_orders']} working orders",
            ),
        ]
        if pending is not None:
            lines.append(
                (
                    "Pending activation",
                    f"{pending['direction']} at next open (signal "
                    f"{pending['signal_time'].isoformat()})",
                )
            )
    lines += [
        (
            "Estimated total costs",
            "unavailable"
            if report["total_cost_estimate"] is None
            else money(report["total_cost_estimate"]),
        ),
        ("Modeled cash costs", money(stats["known_cash_costs"])),
        ("Remaining base units", str(stats["remaining_base_units"])),
        ("Remaining USD notional", money(stats["remaining_notional_usd"])),
        ("Rejected entries", str(stats["rejected_entries"])),
    ]
    for overlap in report["holdout_overlap"]:
        lines.append(
            (
                "Holdout overlap",
                f"{overlap['study']} [{overlap['start'].isoformat()}, "
                f"{overlap['end'].isoformat()}); not for parameter selection",
            )
        )
    if path is not None:
        lines.append(("Results", str(path)))
    return lines


def print_report(report, path=None):
    print_report_table(report_lines(report, path), report["notes"],
                       report.get("online_differences", ()))
