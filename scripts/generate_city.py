#!/usr/bin/env python3
"""Generate a self-hosted isometric Contribution City SVG from GitHub activity.

Uses only the Python standard library so GitHub Actions runs in ~2 seconds with
zero package installs. Fetches data via GitHub GraphQL API when GITHUB_TOKEN is
present, falling back to GitHub's public contributions calendar endpoint.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from xml.sax.saxutils import escape

GRAPHQL_URL = "https://api.github.com/graphql"
CALENDAR_URL = "https://github.com/users/{username}/contributions"
USER_AGENT = "shaddhow-contribution-city/1.0"

GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
            weekday
          }
        }
      }
    }
  }
}
"""

# Palette aligned with unified github-dark architectural theme (#0D1117 / #161B22 / #30363D)
TIER_COLORS: dict[int, tuple[str, str, str]] = {
    # tier: (top_face, left_face, right_face)
    0: ("#1C2330", "#141A24", "#0E131B"),
    1: ("#26A641", "#1B7A30", "#115320"),
    2: ("#39D353", "#26A641", "#196C2E"),
    3: ("#58A6FF", "#1F6FEB", "#1158C7"),
    4: ("#A371F7", "#8957E5", "#6E40C9"),
}


@dataclass(frozen=True)
class ContributionDay:
    date: str
    count: int
    weekday: int  # 0 = Sunday .. 6 = Saturday


@dataclass(frozen=True)
class CityStats:
    total: int
    active_days: int
    longest_streak: int
    current_streak: int
    busiest_count: int
    busiest_date: str


def parse_graphql_response(payload: dict) -> list[list[ContributionDay]]:
    """Extract weekly grid of ContributionDay objects from GitHub GraphQL JSON."""
    if not isinstance(payload, dict):
        raise ValueError("GraphQL payload must be a JSON object")
    if payload.get("errors"):
        messages = ", ".join(str(e.get("message", e)) for e in payload["errors"])
        raise ValueError(f"GitHub GraphQL error: {messages}")

    user = (payload.get("data") or {}).get("user")
    if not user:
        raise ValueError("GitHub user not found in GraphQL response")

    calendar = (
        user.get("contributionsCollection", {}).get("contributionCalendar") or {}
    )
    raw_weeks = calendar.get("weeks") or []
    weeks: list[list[ContributionDay]] = []
    for week in raw_weeks:
        days: list[ContributionDay] = []
        for idx, day in enumerate(week.get("contributionDays") or []):
            date_str = str(day.get("date", "")).strip()
            count = max(0, int(day.get("contributionCount", 0)))
            weekday = int(day.get("weekday", idx))
            if date_str:
                days.append(ContributionDay(date=date_str, count=count, weekday=weekday))
        if days:
            weeks.append(days)
    return weeks


_TD_TAG_RE = re.compile(r"<td\b([^>]*\bdata-date=\"\d{4}-\d{2}-\d{2}\"[^>]*)>", re.IGNORECASE)
_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
_TOOLTIP_RE = re.compile(
    r'<tool-tip\b[^>]*\bfor="([^"]+)"[^>]*>([^<]+)</tool-tip>', re.IGNORECASE
)
_COUNT_RE = re.compile(r"(\d[\d,]*)\s+contribution", re.IGNORECASE)


def parse_calendar_html(html: str) -> list[list[ContributionDay]]:
    """Parse GitHub's public /users/<user>/contributions HTML fragment into weeks."""
    if not html or not isinstance(html, str):
        return []

    tooltip_counts: dict[str, int] = {}
    for cell_id, text in _TOOLTIP_RE.findall(html):
        match = _COUNT_RE.search(text)
        tooltip_counts[cell_id] = int(match.group(1).replace(",", "")) if match else 0

    by_date: dict[str, ContributionDay] = {}
    for attr_blob in _TD_TAG_RE.findall(html):
        attrs = dict(_ATTR_RE.findall(attr_blob))
        date_str = attrs.get("data-date", "").strip()
        if not date_str:
            continue
        cell_id = attrs.get("id", "")
        if "data-count" in attrs and attrs["data-count"].isdigit():
            count = int(attrs["data-count"])
        elif cell_id in tooltip_counts:
            count = tooltip_counts[cell_id]
        else:
            # Fallback to data-level approximation if tooltip missing
            level = int(attrs.get("data-level", "0") or 0)
            count = (0, 1, 4, 8, 14)[min(max(level, 0), 4)]
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
            # Convert Python weekday (Mon=0..Sun=6) to GitHub weekday (Sun=0..Sat=6)
            weekday = (dt.weekday() + 1) % 7
        except ValueError:
            continue
        by_date[date_str] = ContributionDay(date=date_str, count=max(0, count), weekday=weekday)

    if not by_date:
        return []

    sorted_days = [by_date[d] for d in sorted(by_date)]
    weeks: list[list[ContributionDay]] = []
    current_week: list[ContributionDay] = []
    for day in sorted_days:
        if day.weekday == 0 and current_week:
            weeks.append(current_week)
            current_week = []
        current_week.append(day)
    if current_week:
        weeks.append(current_week)
    return weeks


def fetch_contributions(username: str, token: str | None = None, timeout: int = 20) -> list[list[ContributionDay]]:
    """Fetch contribution weeks from GitHub GraphQL (with token) or public HTML."""
    clean_user = username.strip()
    if not clean_user or not re.fullmatch(r"[A-Za-z0-9-]+", clean_user):
        raise ValueError(f"Invalid GitHub username: {username!r}")

    if token:
        body = json.dumps({"query": GRAPHQL_QUERY, "variables": {"login": clean_user}}).encode("utf-8")
        req = urllib.request.Request(
            GRAPHQL_URL,
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return parse_graphql_response(payload)

    req = urllib.request.Request(
        CALENDAR_URL.format(username=clean_user),
        headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    weeks = parse_calendar_html(html)
    if not weeks:
        raise ValueError(f"No contribution calendar data found for user {clean_user!r}")
    return weeks


def compute_stats(weeks: Iterable[Iterable[ContributionDay]]) -> CityStats:
    """Compute totals, streaks, and busiest day across chronological contribution days."""
    days = sorted((d for week in weeks for d in week), key=lambda d: d.date)
    if not days:
        return CityStats(0, 0, 0, 0, 0, "—")

    total = 0
    active_days = 0
    longest_streak = 0
    running_streak = 0
    busiest_count = 0
    busiest_date = "—"

    for day in days:
        total += day.count
        if day.count > 0:
            active_days += 1
            running_streak += 1
            if running_streak > longest_streak:
                longest_streak = running_streak
            if day.count >= busiest_count:
                busiest_count = day.count
                busiest_date = day.date
        else:
            running_streak = 0

    # Current streak: trailing active days, allowing today (last entry) to be 0 if yesterday was active
    current_streak = 0
    idx = len(days) - 1
    if idx >= 0 and days[idx].count == 0:
        idx -= 1
    while idx >= 0 and days[idx].count > 0:
        current_streak += 1
        idx -= 1

    return CityStats(
        total=total,
        active_days=active_days,
        longest_streak=longest_streak,
        current_streak=current_streak,
        busiest_count=busiest_count,
        busiest_date=busiest_date,
    )


def _tier_for_count(count: int, max_count: int) -> int:
    if count <= 0:
        return 0
    if max_count <= 1:
        return 2
    ratio = math.log1p(count) / math.log1p(max_count)
    if ratio < 0.30:
        return 1
    if ratio < 0.58:
        return 2
    if ratio < 0.82:
        return 3
    return 4


def _building_height(count: int, max_count: int, max_height: float = 82.0) -> float:
    if count <= 0:
        return 3.0
    if max_count <= 0:
        return 10.0
    # Smooth log+linear blend so medium days look architectural while peak days tower
    norm = (0.55 * (math.log1p(count) / math.log1p(max_count))) + (0.45 * (count / max_count))
    return round(10.0 + norm * (max_height - 10.0), 2)


def _format_short_date(iso_date: str) -> str:
    if not iso_date or iso_date == "—":
        return "—"
    try:
        return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%b %d, %Y")
    except ValueError:
        return iso_date


def _iso_project(col: int, row: int, origin_x: float, origin_y: float, dx: float, dy: float) -> tuple[float, float]:
    """Project (week_col, day_row) onto 2D isometric coordinates."""
    x = origin_x + (col - row) * dx
    y = origin_y + (col + row) * dy
    return x, y


def _render_building(
    cx: float,
    cy: float,
    dx: float,
    dy: float,
    height: float,
    tier: int,
    animate_beacon: bool,
    progress: float = 0.0,
) -> str:
    """Render one isometric 3D building prism with a continuous 9s build/rebuild SMIL loop."""
    top_color, left_color, right_color = TIER_COLORS[tier]
    # Slightly inset footprint so streets appear cleanly between buildings
    s = 0.84
    w = dx * s
    h = dy * s

    # Base diamond corners: N, E, S, W
    bx_n, by_n = cx, cy - h
    bx_e, by_e = cx + w, cy
    bx_s, by_s = cx, cy + h
    bx_w, by_w = cx - w, cy

    # Roof diamond corners shifted up by `height`
    tx_n, ty_n = bx_n, by_n - height
    tx_e, ty_e = bx_e, by_e - height
    tx_s, ty_s = bx_s, by_s - height
    tx_w, ty_w = bx_w, by_w - height

    full_left = f"{tx_w:.1f},{ty_w:.1f} {tx_s:.1f},{ty_s:.1f} {bx_s:.1f},{by_s:.1f} {bx_w:.1f},{by_w:.1f}"
    full_right = f"{tx_s:.1f},{ty_s:.1f} {tx_e:.1f},{ty_e:.1f} {bx_e:.1f},{by_e:.1f} {bx_s:.1f},{by_s:.1f}"
    full_top = f"{tx_n:.1f},{ty_n:.1f} {tx_e:.1f},{ty_e:.1f} {tx_s:.1f},{ty_s:.1f} {tx_w:.1f},{ty_w:.1f}"

    if tier <= 1:
        return (
            f'<polygon points="{full_left}" fill="{left_color}" />'
            f'<polygon points="{full_right}" fill="{right_color}" />'
            f'<polygon points="{full_top}" fill="{top_color}" />'
        )

    flat_left = f"{bx_w:.1f},{by_w:.1f} {bx_s:.1f},{by_s:.1f} {bx_s:.1f},{by_s:.1f} {bx_w:.1f},{by_w:.1f}"
    flat_right = f"{bx_s:.1f},{by_s:.1f} {bx_e:.1f},{by_e:.1f} {bx_e:.1f},{by_e:.1f} {bx_s:.1f},{by_s:.1f}"
    flat_top = f"{bx_n:.1f},{by_n:.1f} {bx_e:.1f},{by_e:.1f} {bx_s:.1f},{by_s:.1f} {bx_w:.1f},{by_w:.1f}"

    # 9s continuous construction loop: flat -> smooth rise -> hold skyline -> fold down
    p = min(max(progress, 0.0), 1.0)
    t_start = round(0.02 + p * 0.22, 3)
    t_peak = round(t_start + 0.10, 3)
    t_hold = round(0.78 + p * 0.07, 3)
    t_end = round(t_hold + 0.08, 3)
    key_times = f"0;{t_start};{t_peak};{t_hold};{t_end};1"
    splines = "0 0 1 1;0.22 1 0.36 1;0 0 1 1;0.4 0 0.8 1;0 0 1 1"
    loop_dur = "9s"

    parts = [
        f'<polygon points="{flat_left}" fill="{left_color}">'
        f'<animate attributeName="points" values="{flat_left};{flat_left};{full_left};{full_left};{flat_left};{flat_left}" '
        f'keyTimes="{key_times}" calcMode="spline" keySplines="{splines}" dur="{loop_dur}" repeatCount="indefinite" />'
        "</polygon>",
        f'<polygon points="{flat_right}" fill="{right_color}">'
        f'<animate attributeName="points" values="{flat_right};{flat_right};{full_right};{full_right};{flat_right};{flat_right}" '
        f'keyTimes="{key_times}" calcMode="spline" keySplines="{splines}" dur="{loop_dur}" repeatCount="indefinite" />'
        "</polygon>",
        f'<polygon points="{flat_top}" fill="{top_color}">'
        f'<animate attributeName="points" values="{flat_top};{flat_top};{full_top};{full_top};{flat_top};{flat_top}" '
        f'keyTimes="{key_times}" calcMode="spline" keySplines="{splines}" dur="{loop_dur}" repeatCount="indefinite" />'
        "</polygon>",
    ]

    # Lit skyscraper windows light up as each tower finishes rising and dim on rebuild
    if tier >= 3 and height >= 36.0:
        win_color = "#F8FAFC" if tier == 4 else "#E0F2FE"
        win_on = round(min(t_peak + 0.02, t_hold - 0.02), 3)
        win_times = f"0;{t_peak};{win_on};{t_hold};{t_end};1"
        floors = min(4, int((height - 14) // 14))
        for f_idx in range(floors):
            wy = ty_s + 10.0 + f_idx * 13.0
            wx_l = cx - w * 0.45
            wx_r = cx + w * 0.45
            parts.append(
                f'<rect x="{wx_l:.1f}" y="{wy:.1f}" width="2.8" height="3.2" rx="0.6" fill="{win_color}" fill-opacity="0">'
                f'<animate attributeName="fill-opacity" values="0;0;0.78;0.78;0;0" keyTimes="{win_times}" dur="{loop_dur}" repeatCount="indefinite" />'
                "</rect>"
            )
            parts.append(
                f'<rect x="{wx_r - 2.8:.1f}" y="{wy:.1f}" width="2.8" height="3.2" rx="0.6" fill="{win_color}" fill-opacity="0">'
                f'<animate attributeName="fill-opacity" values="0;0;0.55;0.55;0;0" keyTimes="{win_times}" dur="{loop_dur}" repeatCount="indefinite" />'
                "</rect>"
            )

    # Rooftop beacon + subtle holographic build spire on peak towers
    if animate_beacon and tier == 4:
        spire_top = ty_n - 9.0
        b_on = round(min(t_peak + 0.02, t_hold - 0.02), 3)
        b_times = f"0;{t_peak};{b_on};{t_hold};{t_end};1"
        parts.append(
            f'<line x1="{cx:.1f}" y1="{ty_n + h * 0.4:.1f}" x2="{cx:.1f}" y2="{spire_top:.1f}" stroke="#D2A8FF" stroke-width="1.2" stroke-opacity="0">'
            f'<animate attributeName="stroke-opacity" values="0;0;0.85;0.85;0;0" keyTimes="{b_times}" dur="{loop_dur}" repeatCount="indefinite" />'
            "</line>"
        )
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{spire_top:.1f}" r="2.2" fill="#D2A8FF" opacity="0">'
            f'<animate attributeName="opacity" values="0;0;1;0.3;1;0;0" keyTimes="0;{t_peak};{b_on};{round((b_on + t_hold) / 2, 3)};{t_hold};{t_end};1" dur="{loop_dur}" repeatCount="indefinite" />'
            "</circle>"
        )

    return "".join(parts)


def render_city_svg(
    username: str,
    weeks: list[list[ContributionDay]],
    *,
    updated_at: str | None = None,
) -> str:
    """Render the complete isometric Contribution City SVG string."""
    safe_user = escape(username.strip() or "developer")
    stats = compute_stats(weeks)
    all_days = [d for week in weeks for d in week]
    max_count = max((d.count for d in all_days), default=0)

    # Zoom into the most recent 26 weeks (6 months) so towers render ~1.8x larger & dramatic
    # while footer KPIs still reflect the full 1-year contribution totals.
    trimmed_weeks = weeks[-26:]
    num_weeks = max(len(trimmed_weeks), 1)

    width, height = 840, 420
    dx = 18.0
    dy = 5.0
    # Center the 26x7 diamond grid horizontally around width/2 and keep vertical bounds in [66, 335]
    origin_x = (width / 2.0) - ((num_weeks - 1 - 6) / 2.0) * dx
    origin_y = 148.0

    # Baseplate diamond corners surrounding the full grid
    pad = 0.85
    bp_n = _iso_project(-pad, -pad, origin_x, origin_y, dx, dy)
    bp_e = _iso_project(num_weeks - 1 + pad, -pad, origin_x, origin_y, dx, dy)
    bp_s = _iso_project(num_weeks - 1 + pad, 6 + pad, origin_x, origin_y, dx, dy)
    bp_w = _iso_project(-pad, 6 + pad, origin_x, origin_y, dx, dy)
    base_depth = 14.0

    # Build depth-sorted cells (painter's algorithm: smaller col + row drawn first)
    cells: list[tuple[int, int, ContributionDay]] = []
    for col, week in enumerate(trimmed_weeks):
        for day in week:
            cells.append((col, day.weekday, day))
    cells.sort(key=lambda item: (item[0] + item[1], item[0]))

    # Compute wave progress across active columns so the city builds smoothly left-to-right
    active_cols = [col for col, _, day in cells if day.count > 0]
    min_active_col = min(active_cols) if active_cols else 0
    max_active_col = max(active_cols) if active_cols else max(num_weeks - 1, 1)
    active_span = max(max_active_col - min_active_col, 1)

    buildings_svg: list[str] = []
    beacon_idx = 0
    for col, row, day in cells:
        cx, cy = _iso_project(col, row, origin_x, origin_y, dx, dy)
        tier = _tier_for_count(day.count, max_count)
        b_height = _building_height(day.count, max_count)
        animate = tier == 4 and beacon_idx < 14
        if animate:
            beacon_idx += 1
        col_progress = (col - min_active_col) / active_span
        progress = min(1.0, max(0.0, col_progress * 0.88 + (row / 6.0) * 0.12))
        buildings_svg.append(
            _render_building(
                cx,
                cy,
                dx,
                dy,
                b_height,
                tier,
                animate,
                progress=progress,
            )
        )

    # Subtle deterministic starfield in the dark sky
    stars = [
        (72, 88, 1.1, 0.35), (138, 76, 1.4, 0.5), (210, 102, 1.0, 0.3),
        (300, 80, 1.2, 0.4), (410, 72, 1.5, 0.55), (520, 84, 1.1, 0.35),
        (620, 74, 1.3, 0.45), (710, 92, 1.0, 0.35), (776, 80, 1.4, 0.5),
        (104, 126, 1.0, 0.25), (748, 130, 1.2, 0.35), (672, 112, 1.0, 0.3),
    ]
    stars_svg = "".join(
        f'<circle cx="{sx}" cy="{sy}" r="{sr}" fill="#94A3B8" fill-opacity="{so}" />'
        for sx, sy, sr, so in stars
    )

    updated_label = escape(
        updated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d UTC")
    )
    busiest_label = (
        f"{stats.busiest_count} ({_format_short_date(stats.busiest_date)})"
        if stats.busiest_count > 0
        else "0"
    )

    return f'''<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" fill="none" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Contribution City for @{safe_user}">
  <defs>
    <linearGradient id="cityBg" x1="0" y1="0" x2="{width}" y2="{height}" gradientUnits="userSpaceOnUse">
      <stop offset="0%" stop-color="#0D1117" />
      <stop offset="52%" stop-color="#101620" />
      <stop offset="100%" stop-color="#0D1117" />
    </linearGradient>
    <radialGradient id="cityGlow" cx="50%" cy="54%" r="44%">
      <stop offset="0%" stop-color="#58A6FF" stop-opacity="0.14">
        <animate attributeName="stop-opacity" values="0.09;0.18;0.09" dur="5.2s" repeatCount="indefinite" />
      </stop>
      <stop offset="55%" stop-color="#3FB950" stop-opacity="0.06">
        <animate attributeName="stop-opacity" values="0.03;0.09;0.03" dur="5.2s" repeatCount="indefinite" />
      </stop>
      <stop offset="100%" stop-color="#0D1117" stop-opacity="0" />
    </radialGradient>
    <linearGradient id="baseTop" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#161B22" />
      <stop offset="100%" stop-color="#0D1117" />
    </linearGradient>
  </defs>

  <!-- Outer Card -->
  <rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="16" fill="url(#cityBg)" stroke="#30363D" stroke-width="1.5" />
  <rect x="2" y="2" width="{width - 4}" height="{height - 4}" rx="15" fill="url(#cityGlow)" />

  <!-- Sky Stars -->
  <g>{stars_svg}</g>

  <!-- Header -->
  <g>
    <text x="28" y="40" font-family="'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif" font-size="19" font-weight="700" fill="#F0F6FC" letter-spacing="0.3">CONTRIBUTION CITY</text>
    <rect x="234" y="21" width="104" height="24" rx="6" fill="#161B22" stroke="#30363D" />
    <text x="286" y="37" text-anchor="middle" font-family="'Cascadia Code', Consolas, 'Liberation Mono', monospace" font-size="12" font-weight="700" fill="#58A6FF">@{safe_user}</text>
    <text x="28" y="61" font-family="'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif" font-size="13" fill="#9CA3AF">26-week live skyline — towers rise with daily commit intensity</text>

    <!-- Live Sync Pill -->
    <rect x="598" y="21" width="214" height="28" rx="14" fill="#161B22" stroke="#30363D" />
    <circle cx="614" cy="35" r="3.8" fill="#3FB950">
      <animate attributeName="opacity" values="1;0.35;1" dur="2.2s" repeatCount="indefinite" />
    </circle>
    <text x="626" y="39" font-family="'Cascadia Code', Consolas, 'Liberation Mono', monospace" font-size="11.5" font-weight="600" fill="#E6EDF3">SYNCED {updated_label}</text>
  </g>

  <!-- Isometric Baseplate -->
  <g>
    <polygon points="{bp_w[0]:.1f},{bp_w[1]:.1f} {bp_s[0]:.1f},{bp_s[1]:.1f} {bp_s[0]:.1f},{bp_s[1] + base_depth:.1f} {bp_w[0]:.1f},{bp_w[1] + base_depth:.1f}" fill="#161B22" />
    <polygon points="{bp_s[0]:.1f},{bp_s[1]:.1f} {bp_e[0]:.1f},{bp_e[1]:.1f} {bp_e[0]:.1f},{bp_e[1] + base_depth:.1f} {bp_s[0]:.1f},{bp_s[1] + base_depth:.1f}" fill="#0B0F14" />
    <polygon points="{bp_n[0]:.1f},{bp_n[1]:.1f} {bp_e[0]:.1f},{bp_e[1]:.1f} {bp_s[0]:.1f},{bp_s[1]:.1f} {bp_w[0]:.1f},{bp_w[1]:.1f}" fill="url(#baseTop)" stroke="#30363D" stroke-width="1" />
  </g>

  <!-- Isometric Skyline -->
  <g>{"".join(buildings_svg)}</g>

  <!-- Legend -->
  <g font-family="'Cascadia Code', Consolas, 'Liberation Mono', monospace" font-size="11" fill="#8B949E">
    <text x="604" y="328">LOW</text>
    <rect x="634" y="319" width="13" height="11" rx="2" fill="#1C2330" stroke="#30363D" />
    <rect x="652" y="319" width="13" height="11" rx="2" fill="#26A641" />
    <rect x="670" y="319" width="13" height="11" rx="2" fill="#39D353" />
    <rect x="688" y="319" width="13" height="11" rx="2" fill="#58A6FF" />
    <rect x="706" y="319" width="13" height="11" rx="2" fill="#A371F7" />
    <text x="726" y="328">PEAK</text>
  </g>

  <!-- Footer KPI Strip -->
  <line x1="28" y1="344" x2="{width - 28}" y2="344" stroke="#21262D" stroke-width="1" />
  <g font-family="'Segoe UI', -apple-system, BlinkMacSystemFont, Roboto, Helvetica, Arial, sans-serif">
    <text x="28" y="368" font-family="'Cascadia Code', Consolas, 'Liberation Mono', monospace" font-size="11" font-weight="700" fill="#8B949E" letter-spacing="0.6">CONTRIBUTIONS (1Y)</text>
    <text x="28" y="396" font-size="24" font-weight="700" fill="#F0F6FC">{stats.total:,}</text>

    <text x="236" y="368" font-family="'Cascadia Code', Consolas, 'Liberation Mono', monospace" font-size="11" font-weight="700" fill="#8B949E" letter-spacing="0.6">ACTIVE DAYS</text>
    <text x="236" y="396" font-size="24" font-weight="700" fill="#3FB950">{stats.active_days}</text>

    <text x="414" y="368" font-family="'Cascadia Code', Consolas, 'Liberation Mono', monospace" font-size="11" font-weight="700" fill="#8B949E" letter-spacing="0.6">LONGEST STREAK</text>
    <text x="414" y="396" font-size="24" font-weight="700" fill="#58A6FF">{stats.longest_streak}d</text>

    <text x="604" y="368" font-family="'Cascadia Code', Consolas, 'Liberation Mono', monospace" font-size="11" font-weight="700" fill="#8B949E" letter-spacing="0.6">BUSIEST DAY</text>
    <text x="604" y="396" font-size="20" font-weight="700" fill="#D2A8FF">{escape(busiest_label)}</text>
  </g>
</svg>
'''


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate isometric Contribution City SVG.")
    parser.add_argument("--username", required=True, help="GitHub username")
    parser.add_argument("--output", default="assets/contribution-city.svg", help="Output SVG path")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    try:
        weeks = fetch_contributions(args.username, token=token)
    except (urllib.error.URLError, ValueError) as exc:
        print(f"Error fetching contributions for {args.username}: {exc}", file=sys.stderr)
        return 1

    svg = render_city_svg(args.username, weeks)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(svg, encoding="utf-8")
    stats = compute_stats(weeks)
    print(
        f"Generated {out_path} for @{args.username}: "
        f"{stats.total} contributions, {stats.active_days} active days, "
        f"longest streak {stats.longest_streak}d, busiest {stats.busiest_count} ({stats.busiest_date})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
