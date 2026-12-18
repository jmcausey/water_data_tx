"""Small dependency-free SVG chart writer shared by the report commands."""
from __future__ import annotations

import html
from pathlib import Path
from typing import Sequence


def write_svg_chart(
    title: str,
    rows: Sequence[object],
    panels: Sequence[tuple[str, Sequence[tuple[str, str, str]]]],
    output: Path,
    source_note: str = "Source: locally stored TWDB daily observations.",
) -> None:
    """Write a multi-panel time-series chart; each panel has its own numeric scale.

    Each series is (legend label, row key, stroke color). NULL values create
    gaps instead of being plotted as zero.
    """
    if not rows:
        raise ValueError("Cannot create a chart without observations")

    width, left, right = 1120, 112, 1080
    panel_height, panel_gap, top = 205, 64, 125
    height = top + len(panels) * (panel_height + panel_gap) + 65
    dates = [str(row["observation_date"]) for row in rows]
    safe_title = html.escape(title)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="chart-title">',
        f'<title id="chart-title">{safe_title}</title>',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<text x="{left}" y="48" font-family="sans-serif" font-size="27" '
        f'font-weight="bold" fill="#172033">{safe_title}</text>',
        f'<text x="{left}" y="78" font-family="sans-serif" font-size="14" '
        f'fill="#526071">{dates[0]} through {dates[-1]} · {len(rows)} observations</text>',
    ]
    x_positions = (
        [left + (right - left) / 2] if len(rows) == 1 else
        [left + i * (right - left) / (len(rows) - 1) for i in range(len(rows))]
    )
    for panel_index, (panel_title, series) in enumerate(panels):
        y_top = top + panel_index * (panel_height + panel_gap)
        plot_top, plot_bottom = y_top + 28, y_top + panel_height - 35
        values = [
            float(row[key]) for _, key, _ in series
            for row in rows if row[key] is not None
        ]
        parts.append(
            f'<text x="{left}" y="{y_top}" font-family="sans-serif" font-size="18" '
            f'font-weight="bold" fill="#172033">{html.escape(panel_title)}</text>'
        )
        if not values:
            parts.append(
                f'<text x="{left}" y="{plot_top + 35}" font-family="sans-serif" '
                'font-size="14" fill="#64748b">No measurements available</text>'
            )
            continue
        low, high = min(values), max(values)
        spread = high - low
        padding = spread * 0.10 if spread else max(abs(high) * 0.02, 1.0)
        low, high = low - padding, high + padding
        for tick in range(5):
            value = high - tick * (high - low) / 4
            y = plot_top + tick * (plot_bottom - plot_top) / 4
            parts.append(
                f'<line x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}" '
                'stroke="#e2e8f0" stroke-width="1"/>'
            )
            digits = 0 if abs(value) >= 1000 else 1 if abs(value) >= 10 else 2
            parts.append(
                f'<text x="{left - 12}" y="{y + 5:.1f}" text-anchor="end" '
                f'font-family="sans-serif" font-size="12" fill="#475569">'
                f'{value:,.{digits}f}</text>'
            )
        label_indexes = sorted(set(
            round(i * (len(rows) - 1) / max(1, min(4, len(rows) - 1)))
            for i in range(min(5, len(rows)))
        ))
        for index in label_indexes:
            parts.append(
                f'<text x="{x_positions[index]:.1f}" y="{plot_bottom + 23}" '
                'text-anchor="middle" font-family="sans-serif" font-size="11" '
                f'fill="#475569">{html.escape(dates[index])}</text>'
            )
        for label, key, color in series:
            segments: list[list[str]] = []
            points: list[str] = []
            for x, row in zip(x_positions, rows):
                raw = row[key]
                if raw is None:
                    if points:
                        segments.append(points)
                        points = []
                    continue
                y = plot_bottom - (float(raw) - low) * (plot_bottom - plot_top) / (high - low)
                points.append(f"{x:.1f},{y:.1f}")
            if points:
                segments.append(points)
            for segment in segments:
                if len(segment) > 1:
                    parts.append(
                        f'<polyline points="{" ".join(segment)}" fill="none" '
                        f'stroke="{color}" stroke-width="2.5" stroke-linejoin="round" '
                        'stroke-linecap="round"/>'
                    )
                else:
                    x, y = segment[0].split(",")
                    parts.append(f'<circle cx="{x}" cy="{y}" r="3" fill="{color}"/>')
        legend_x, legend_y = left, y_top + panel_height + 18
        for label, _key, color in series:
            parts.extend([
                f'<line x1="{legend_x}" y1="{legend_y - 4}" x2="{legend_x + 23}" '
                f'y2="{legend_y - 4}" stroke="{color}" stroke-width="3"/>',
                f'<text x="{legend_x + 30}" y="{legend_y}" font-family="sans-serif" '
                f'font-size="12" fill="#334155">{html.escape(label)}</text>',
            ])
            legend_x += max(145, len(label) * 7 + 45)
    parts.append(
        f'<text x="{left}" y="{height - 22}" font-family="sans-serif" '
        f'font-size="11" fill="#64748b">{html.escape(source_note)}</text>'
    )
    parts.append("</svg>")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(parts) + "\n", encoding="utf-8")
