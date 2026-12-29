# Executive Bento Native Vega-Lite Templates (Mode 3)

This reference provides production-verified Vega-Lite v5/v6 templates for **Mode 3 (`Executive Bento` visual tier)**. These designs render **natively inside CX Insights Configurable Dashboards** without needing an external web server.

---

## 1. Native Console Rendering Rules (Vega-Lite v6 Strict Contract)

CX Insights renders each Tab on an **8-column dense Material card grid** (`120px` row height units, `16px` gap, `36px` widget title bar, Vega-Embed SVG engine):

1. **Flat Tab-to-Chart Layout**: Place `chart` widgets directly inside each Tab `container.widgets` (no nested Section `container`s). This removes collapsible section banners and packs all cards cleanly across the 8 columns.
2. **Coordinate System (`[0..100]`)**: For bespoke multi-element cards (hero panels, KPI sparklines, pill toggles, monogram leaderboards, 3-card narrative banners), encode quantitative `x`/`x2`/`y`/`y2` channels with `scale: {domain: [0, 100]}`, `axis: null`, and `datum` / transform-computed positions.
3. **Top-Level `layer` Only**: Never use `hconcat` or `vconcat` in bento cards. Compose sub-elements inside a single top-level `layer` array.
4. **Explicit `"type"` on Every Encoding Channel**: Every channel carrying `"field"` or `"datum"` (`x`, `x2`, `y`, `y2`, `text`, `theta`, `color`, `tooltip`) MUST explicitly declare `"type"` (`"quantitative"`, `"nominal"`, `"ordinal"`, or `"temporal"`). Omitting `"type"` triggers runtime exceptions in Vega-Lite v6.
5. **Interactive `params` Rules**:
   - Never put `params` at the top level of a `layer` spec (causes duplicate signal registration errors).
   - Attach `"params"` strictly to **one** leaf child layer (e.g., an invisible hit-rect layer with `"opacity": 0.001` placed *above* the pill background and pill text layers so clicking anywhere on a pill label fires the selection!).
6. **Minimum Card Height**: Keep `height >= 2` (`240px+`) on rich bento KPI cards so sparklines, pills, and sub-labels never clip.
7. **Zero Em Dashes**: Never use Unicode or HTML em-dash entities in titles, pill text, or narrative cards; use `|`, `:`, or `-`.
8. **Clean Executive Mode**: For customer/leadership readouts, keep card chrome clean by omitting synthetic status badges (`Partial`, `Complete`, `Needs setup`) on KPI cards and tables; document setup prerequisites on a dedicated Info tab and keep explicit X/Y axis titles on all charts.
9. **Multi-Layer Bar Sorting & Shared Axis Rules**: Set `"sort": null` on every layer of a multi-layer bar chart and order rows in SQL (`ORDER BY ...`) so layers stay aligned. Never set `"axis": null` on a sibling layer sharing an axis scale with a titled layer, or Vega-Lite suppresses the axis title.

---

## 2. Recommended 8-Column Executive Bento Grid (Tab 1)

| Row | Widgets (Columns across 8-col grid) | Width x Height |
| :--- | :--- | :--- |
| Top Left | **Hero Containment Overview** (Daily ramp + 3-part stacked outcome bar) | `4 x 4` |
| Top Right (Row 1) | **KPI Sparkline 1** (E2E Latency p50/p95) + **KPI Sparkline 2** (Tool Reliability) | `2 x 2` + `2 x 2` |
| Top Right (Row 2) | **KPI Sparkline 3** (Client Sentiment) + **KPI Sparkline 4** (Escalation & Friction) | `2 x 2` + `2 x 2` |
| Middle Row | **Interactive Pill-Toggle Breakdown** (`3x3`) + **Center-Labeled Donut** (`2x3`) + **Monogram Leaderboard** (`3x3`) | `3+2+3 = 8` |
| Bottom Row | **Executive Readout Takeaways** (3 tinted narrative cards computed live from SQL) | `8 x 2` |

---

## 3. Seven Reusable Bento Archetypes

### Archetype 1: Hero Containment Card (`SCORE_CARD`, `4x4`)
Displays a soft gradient border, headline containment `%`, pill badge (`contained / total`), secondary reliability badge, daily bar ramp highlighting the peak day, and a 3-segment stacked resolution bar (`Resolved` / `Partial` / `Escalated`).

Required SQL columns: `full_day`, `day_idx`, `total_days`, `day_chats`, `day_contained`, `total_chats`, `contained_chats`, `containment_pct`, `resolved_pct`, `partial_pct`, `escalated_pct`, `peak_chats`, `peak_day`, `first_day`, `last_day`, `tool_reliability_pct`.

```json
{
  "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
  "width": "container",
  "height": "container",
  "padding": 4,
  "config": {"view": {"stroke": null}, "font": "Google Sans, Roboto, Arial, sans-serif"},
  "data": {"values": []},
  "transform": [
    {"calculate": "format(datum.containment_pct, '.1f') + '%'", "as": "pct_str"},
    {"calculate": "format(datum.contained_chats, ',') + ' / ' + format(datum.total_chats, ',') + ' Contained'", "as": "pill_str"},
    {"calculate": "'Tool Reliability: ' + format(datum.tool_reliability_pct, '.2f') + '%'", "as": "rel_str"},
    {"calculate": "datum.first_day + ' to ' + datum.last_day + ' | Peak: ' + format(datum.peak_chats, ',') + ' (' + datum.peak_day + ')'", "as": "axis_mid"},
    {"calculate": "datum.total_days > 0 ? (92.0 / datum.total_days) : 8.0", "as": "slot_w"},
    {"calculate": "4.0 + datum.day_idx * datum.slot_w + datum.slot_w * 0.16", "as": "bx0"},
    {"calculate": "4.0 + (datum.day_idx + 1) * datum.slot_w - datum.slot_w * 0.16", "as": "bx1"},
    {"calculate": "29.0 + max(4.5, pow(datum.day_chats / max(1, datum.peak_chats), 0.6) * 28.0)", "as": "by1"},
    {"calculate": "datum.day_chats == datum.peak_chats ? '#1E3A8A' : '#2563EB'", "as": "bar_clr"},
    {"calculate": "4.0 + (datum.resolved_pct / 100.0) * 92.0", "as": "s1_end"},
    {"calculate": "datum.s1_end + (datum.partial_pct / 100.0) * 92.0", "as": "s2_end"},
    {"calculate": "'Resolved (' + format(datum.resolved_pct, '.1f') + '%)'", "as": "l1_txt"},
    {"calculate": "'Partial (' + format(datum.partial_pct, '.1f') + '%)'", "as": "l2_txt"},
    {"calculate": "'Transfer (' + format(datum.escalated_pct, '.1f') + '%)'", "as": "l3_txt"}
  ],
  "layer": [
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {
        "type": "rect",
        "cornerRadius": 14,
        "stroke": "#DBEAFE",
        "strokeWidth": 1,
        "color": {
          "gradient": "linear",
          "x1": 0, "y1": 0, "x2": 1, "y2": 1,
          "stops": [
            {"offset": 0, "color": "#EFF6FF"},
            {"offset": 0.6, "color": "#F8FAFC"},
            {"offset": 1, "color": "#FFF7ED"}
          ]
        }
      },
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 1},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 99},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 2},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 99}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "rect", "cornerRadius": 12, "color": "#FFFFFF", "stroke": "#E2E8F0", "strokeWidth": 1},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 3},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 97},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 4},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 97}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "text", "align": "left", "baseline": "top", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 11.5, "fontWeight": 600, "color": "#64748B"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 5},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 93},
        "text": {"value": "Overall Virtual Agent Self-Service Containment"}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "text", "align": "left", "baseline": "top", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 36, "fontWeight": 700, "color": "#0F172A"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 5},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 81},
        "text": {"field": "pct_str", "type": "nominal"}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "rect", "cornerRadius": 9, "color": "#E7F8F3", "stroke": "#A7F3D0", "strokeWidth": 1},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 28},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 60},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 70},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 79}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "text", "align": "center", "baseline": "middle", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 10.5, "fontWeight": 700, "color": "#065F46"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 44},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 74.5},
        "text": {"field": "pill_str", "type": "nominal"}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "rect", "cornerRadius": 9, "color": "#EFF6FF", "stroke": "#BFDBFE", "strokeWidth": 1},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 62},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 95},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 70},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 79}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "text", "align": "center", "baseline": "middle", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 10.5, "fontWeight": 700, "color": "#1E40AF"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 78.5},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 74.5},
        "text": {"field": "rel_str", "type": "nominal"}
      }
    },
    {
      "mark": {"type": "rect", "cornerRadiusTopLeft": 3, "cornerRadiusTopRight": 3, "tooltip": true},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "bx0"},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "bx1"},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 29},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "by1"},
        "color": {"field": "bar_clr", "type": "nominal", "scale": null},
        "tooltip": [
          {"field": "full_day", "type": "nominal", "title": "Date"},
          {"field": "day_chats", "type": "quantitative", "title": "Sessions", "format": ","},
          {"field": "day_contained", "type": "quantitative", "title": "Contained", "format": ","}
        ]
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "text", "align": "center", "baseline": "middle", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 10, "fontWeight": 600, "color": "#64748B"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 50},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 23.5},
        "text": {"field": "axis_mid", "type": "nominal"}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "rect", "cornerRadiusTopLeft": 5, "cornerRadiusBottomLeft": 5, "color": "#2563EB"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 4},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "s1_end"},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 13},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 18.5}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "rect", "color": "#F59E0B"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "s1_end"},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "s2_end"},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 13},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 18.5}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "rect", "cornerRadiusTopRight": 5, "cornerRadiusBottomRight": 5, "color": "#E11D48"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "s2_end"},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 96},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 13},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 18.5}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "text", "align": "left", "baseline": "middle", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 10, "fontWeight": 600, "color": "#334155"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 5},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 8},
        "text": {"field": "l1_txt", "type": "nominal"}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "text", "align": "center", "baseline": "middle", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 10, "fontWeight": 600, "color": "#334155"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 50},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 8},
        "text": {"field": "l2_txt", "type": "nominal"}
      }
    },
    {
      "transform": [{"filter": "datum.day_idx == 0"}],
      "mark": {"type": "text", "align": "right", "baseline": "middle", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 10, "fontWeight": 600, "color": "#334155"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 95},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 8},
        "text": {"field": "l3_txt", "type": "nominal"}
      }
    }
  ]
}
```

### Archetype 2: Compact KPI Card with Pill, Monogram & Sparkline (`SCORE_CARD`, `2x2`)
Renders a bold primary value, corner monogram circle, tinted status pill (`pill_txt`), bottom subtitle (`sub_txt`), and a right-hand gradient area sparkline with a terminal dot.
Required SQL columns: `day_idx`, `day_label`, `day_val`, `main_val`, `pill_val`, `sub_val`.
Palette choices:
- Blue (`#2563EB`, bg `#EFF6FF`, border `#BFDBFE`, text `#1E40AF`)
- Teal (`#0D9488`, bg `#E7F8F3`, border `#A7F3D0`, text `#065F46`)
- Amber (`#D97706`, bg `#FEF6E4`, border `#FDE68A`, text `#92400E`)
- Rose (`#E11D48`, bg `#FFF0F3`, border `#FECDD6`, text `#9F1239`)

### Archetype 3: Interactive Pill-Toggle Breakdown (`BAR`, `3x3`)
Uses a Vega-Lite `point` selection parameter (`q_sel`) attached to a transparent hit-rect layer (`opacity: 0.001`) sitting *above* the pill background and pill label text layers so clicking anywhere on `p50`, `p90`, or `p95` switches the displayed bars live.

Required SQL rows: one row per `(metric_mode, row_idx)` where `metric_mode` is `'p50'`, `'p90'`, or `'p95'`, plus precomputed pill geometry columns `qx0`, `qx1`, `qxc`.

```json
{
  "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
  "width": "container",
  "height": "container",
  "padding": 4,
  "config": {"view": {"stroke": null}, "font": "Google Sans, Roboto, Arial, sans-serif"},
  "data": {"values": []},
  "transform": [
    {"joinaggregate": [{"op": "max", "field": "latency_ms", "as": "q_max"}], "groupby": ["metric_mode"]},
    {"calculate": "74 - datum.row_idx * 18.5", "as": "ry"},
    {"calculate": "datum.ry - 6.5", "as": "y0"},
    {"calculate": "datum.ry - 2.2", "as": "y1"},
    {"calculate": "2 + max(2.5, (datum.latency_ms / max(1, datum.q_max)) * 96.0)", "as": "bx1"},
    {"calculate": "datum.seg_name + ' (' + format(datum.samples, ',') + ')'", "as": "lbl_txt"},
    {"calculate": "format(datum.latency_ms, ',') + ' ms'", "as": "val_txt"},
    {"calculate": "format(datum.slo_pct, '.1f') + '% <= 5s SLO  |  AHT ' + format(datum.aht_sec, '.1f') + 's'", "as": "footer_txt"}
  ],
  "layer": [
    {
      "transform": [{"filter": "datum.row_idx == 0 && datum.metric_mode == 'p50'"}],
      "mark": {"type": "text", "align": "left", "baseline": "middle", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 10.5, "fontWeight": 500, "color": "#64748B"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 2},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 94.5},
        "text": {"value": "Critical path breakdown (click pill)"}
      }
    },
    {
      "transform": [{"filter": "datum.row_idx == 0"}],
      "mark": {"type": "rect", "cornerRadius": 7, "stroke": "#CBD5E1", "strokeWidth": 1},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "qx0"},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "qx1"},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 90},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 99},
        "color": {"condition": {"param": "q_sel", "value": "#1E3A8A"}, "value": "#F1F5F9"}
      }
    },
    {
      "transform": [{"filter": "datum.row_idx == 0"}],
      "mark": {"type": "text", "align": "center", "baseline": "middle", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 10.5, "fontWeight": 700},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "qxc"},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 94.5},
        "text": {"field": "metric_mode", "type": "nominal"},
        "color": {"condition": {"param": "q_sel", "value": "#FFFFFF"}, "value": "#475569"}
      }
    },
    {
      "transform": [{"filter": "datum.row_idx == 0"}],
      "params": [
        {
          "name": "q_sel",
          "select": {"type": "point", "fields": ["metric_mode"], "on": "click", "toggle": false, "clear": false},
          "value": [{"metric_mode": "p50"}]
        }
      ],
      "mark": {"type": "rect", "cornerRadius": 7, "cursor": "pointer", "color": "#000000", "opacity": 0.001, "stroke": null},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "qx0"},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "qx1"},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 90},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 99}
      }
    },
    {
      "transform": [{"filter": {"param": "q_sel"}}],
      "mark": {"type": "rect", "cornerRadius": 4, "color": "#E2E8F0"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 2},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 98},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "y0"},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "y1"}
      }
    },
    {
      "transform": [{"filter": {"param": "q_sel"}}],
      "mark": {"type": "rect", "cornerRadius": 4},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 2},
        "x2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "bx1"},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "y0"},
        "y2": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "y1"},
        "color": {"field": "color", "type": "nominal", "scale": null}
      }
    },
    {
      "transform": [{"filter": {"param": "q_sel"}}],
      "mark": {"type": "text", "align": "left", "baseline": "bottom", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 11, "fontWeight": 700, "color": "#0F172A"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 2},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "ry"},
        "text": {"field": "lbl_txt", "type": "nominal"}
      }
    },
    {
      "transform": [{"filter": {"param": "q_sel"}}],
      "mark": {"type": "text", "align": "right", "baseline": "bottom", "font": "Google Sans, Roboto, Arial, sans-serif", "fontSize": 11, "fontWeight": 700, "color": "#0F172A"},
      "encoding": {
        "x": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "datum": 98},
        "y": {"type": "quantitative", "scale": {"domain": [0, 100]}, "axis": null, "field": "ry"},
        "text": {"field": "val_txt", "type": "nominal"}
      }
    }
  ]
}
```

### Archetype 4: Center-Labeled Donut with Bottom Callout Tiles (`PIE`, `2x3`)
Renders an `arc` ring positioned via `"y": {"expr": "height * 0.35"}`, bold center count (`total_scored`) + subtitle (`"QAI Scored"`), and 3 bottom summary callout boxes at `[3..28]` vertical coordinates.

### Archetype 5: Monogrammed Application / Sub-Agent Leaderboard (`BAR`, `3x3`)
Renders up to 4 to 5 rounded row cards with colored circular monogram badges, bold application title, secondary metric line (`chats · avg_turns · p50_ms`), and right-aligned containment `%`.

### Archetype 6: Progress-Track Bar List (`BAR`, `4x3`)
Replaces plain bars with sleek full-width track capsules (`#E2E8F0` background + colored fill to `bx1`), left-aligned label + volume, and right-aligned percentage. Ideal for Sub-Agent Containment, 5s SLO Compliance, Quality AI Outcome Distribution, and Guardrails Evaluators.

### Archetype 7: Dynamic 3-Card Narrative Takeaway Banner (`SCORE_CARD`, `8x2`)
Renders 3 color-tinted summary cards (`#EFFAF6` green, `#FFFBEB` amber, `#FFF2F4` rose) across `0.6..32.6`, `34.0..66.0`, and `67.4..99.4` with dynamic multi-line copy using Vega-Lite's `split('line1|line2|line3', '|')` array text rendering. See `examples/dashboards_executive_bento.example.yaml` for the complete working YAML across all 7 archetypes.

---

## 8. Interactive Hover Tooltips & Sparkline Crosshairs

CX Insights enables `vega-tooltip` on all Vega-Lite widgets (`SCORE_CARD`, `LINE`, `BAR`). To make daily sparklines and multi-series trend lines effortless to inspect without aiming at tiny dots:

1. **Sparkline KPI Cards (`2x2`)**:
   - Return per-day `day_idx`, `day_label`, `day_val`, and formatted `day_detail` columns alongside the headline `main_txt` / `sub1_txt` / `sub2_txt` scalars.
   - Add contiguous invisible vertical hit-bands (`hx1`/`hx2` via `calculate`, `mark: "rect"`, `fill: "#FFFFFF"`, `opacity: 0.001`, `cursor: "pointer"`) as the top child layer carrying a single leaf `params` (`spark_hover`, `select: {type: "point", fields: ["day_idx"], on: "pointerover", clear: "pointerout"}`) plus `tooltip: [{field: "day_label", type: "nominal", title: "Date"}, {field: "day_detail", type: "nominal", title: "Daily rate"}]`.
   - Drive a vertical dashed crosshair `rule` and an active halo `point` from `spark_hover` so sweeping anywhere across the sparkline snaps cleanly to each day and pinpoints peaks.
2. **Multi-Series Line Charts (`LINE`)**:
   - Place a wide transparent vertical `rule` layer (`strokeWidth: 28`, `opacity: 0.001`) carrying `params` (`hover_date`) and a multi-field `tooltip` array (date + all percentile/metric columns + call count) beneath visible data points, plus a dashed vertical indicator `rule` gated by `hover_date`.
   - Avoid `"axis": null` on sibling layers sharing the same `x`/`y` scale so X-axis and Y-axis titles stay visible.

---

## 9. Local Visual QA Without Console Access

To pixel-check Bento layouts before pushing or when Console preview access is pending, run each tile's SQL through `:generativeInsights`, inject the returned `data.values` into `chart_spec`, and render via `vega-embed` in headless Chrome (`google-chrome --headless=new --screenshot`).
