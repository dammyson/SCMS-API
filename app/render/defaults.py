"""Built-in, original graphic templates seeded on first run (versioned like any other template)."""

from __future__ import annotations

RATIOS = {"1:1": [1080, 1080], "4:5": [1080, 1350], "16:9": [1600, 900]}

_BASE_CSS = """
<style>
 html,body{margin:0;width:{{width}}px;height:{{height}}px;background:{{brand.colors.primary}};
   color:{{brand.colors.text}};font-family:{{brand.font_family}};overflow:hidden}
 .wrap{position:absolute;inset:6%;display:flex;flex-direction:column;justify-content:center;text-align:center}
 .tag{font-weight:800;letter-spacing:.2em;color:{{brand.colors.accent}};font-size:{{(height*0.035)|int}}px}
 .big{font-weight:900;font-size:{{(height*0.11)|int}}px;margin:.2em 0}
 .mid{font-weight:700;font-size:{{(height*0.055)|int}}px}
 .bar{position:absolute;left:0;right:0;bottom:0;height:12%;background:{{brand.colors.accent}};
   color:{{brand.colors.primary}};display:flex;align-items:center;justify-content:center;font-weight:800;
   font-size:{{(height*0.035)|int}}px}
</style>"""


def _tmpl(body: str) -> str:
    return "<!doctype html><html><head><meta charset='utf-8'>" + _BASE_CSS + "</head><body>" + body + \
        "<div class='bar'>{{brand.name}}</div></body></html>"


DEFAULT_TEMPLATES = [
    {
        "slug": "full_time_v1", "name": "Full time score", "category": "match_result",
        "field_schema": {"fields": {
            "home": {"type": "string", "required": True, "max_length": 40},
            "away": {"type": "string", "required": True, "max_length": 40},
            "home_score": {"type": "integer", "required": True},
            "away_score": {"type": "integer", "required": True},
            "status": {"type": "string", "required": False, "max_length": 12},
            "competition": {"type": "string", "required": False, "max_length": 60},
        }},
        "render_config": {
            "ratios": RATIOS,
            "html": _tmpl("<div class='wrap'><div class='tag'>{{f.status or 'FULL TIME'}}</div>"
                          "<div class='mid'>{{f.home}}</div><div class='big'>{{f.home_score}} – {{f.away_score}}"
                          "</div><div class='mid'>{{f.away}}</div><div class='tag'>{{f.competition or ''}}</div>"
                          "</div>"),
            "layout": [
                {"text": "FULL TIME", "y": 0.12, "size": 0.04, "color": "accent"},
                {"field": "home", "y": 0.28, "size": 0.07},
                {"text": "{home_score} – {away_score}", "y": 0.42, "size": 0.16},
                {"field": "away", "y": 0.64, "size": 0.07},
                {"field": "competition", "y": 0.78, "size": 0.035, "color": "accent"},
                {"brand": "name", "y": 0.91, "size": 0.04, "color": "bg"},
            ],
        },
    },
    {
        "slug": "news_v1", "name": "News headline", "category": "news",
        "field_schema": {"fields": {
            "headline": {"type": "string", "required": True, "max_length": 120},
            "label": {"type": "string", "required": False, "max_length": 20},
        }},
        "render_config": {
            "ratios": RATIOS,
            "html": _tmpl("<div class='wrap'><div class='tag'>{{f.label or 'NEWS'}}</div>"
                          "<div class='big' style='font-size:{{(height*0.075)|int}}px'>{{f.headline}}</div></div>"),
            "layout": [
                {"field": "label", "y": 0.18, "size": 0.045, "color": "accent"},
                {"field": "headline", "y": 0.32, "size": 0.075, "max_lines": 5},
                {"brand": "name", "y": 0.91, "size": 0.04, "color": "bg"},
            ],
        },
    },
    {
        "slug": "transfer_v1", "name": "Transfer", "category": "transfer",
        "field_schema": {"fields": {
            "player": {"type": "string", "required": True, "max_length": 60},
            "from": {"type": "string", "required": False, "max_length": 40},
            "to": {"type": "string", "required": True, "max_length": 40},
            "label": {"type": "string", "required": False, "max_length": 20},
        }},
        "render_config": {
            "ratios": RATIOS,
            "html": _tmpl("<div class='wrap'><div class='tag'>{{f.label or 'TRANSFER'}}</div>"
                          "<div class='big'>{{f.player}}</div><div class='mid'>{{f['from'] or ''}} → {{f.to}}</div>"
                          "</div>"),
            "layout": [
                {"field": "label", "y": 0.15, "size": 0.045, "color": "accent"},
                {"field": "player", "y": 0.35, "size": 0.1},
                {"text": "{from} → {to}", "y": 0.58, "size": 0.055},
                {"brand": "name", "y": 0.91, "size": 0.04, "color": "bg"},
            ],
        },
    },
    {
        "slug": "preview_v1", "name": "Match preview", "category": "preview",
        "field_schema": {"fields": {
            "home": {"type": "string", "required": True, "max_length": 40},
            "away": {"type": "string", "required": True, "max_length": 40},
            "kickoff": {"type": "string", "required": True, "max_length": 40},
            "venue": {"type": "string", "required": False, "max_length": 60},
        }},
        "render_config": {
            "ratios": RATIOS,
            "html": _tmpl("<div class='wrap'><div class='tag'>MATCH PREVIEW</div><div class='mid'>{{f.home}}</div>"
                          "<div class='big'>vs</div><div class='mid'>{{f.away}}</div>"
                          "<div class='tag'>{{f.kickoff}} {{f.venue or ''}}</div></div>"),
            "layout": [
                {"text": "MATCH PREVIEW", "y": 0.12, "size": 0.045, "color": "accent"},
                {"field": "home", "y": 0.3, "size": 0.075},
                {"text": "vs", "y": 0.43, "size": 0.08, "color": "accent"},
                {"field": "away", "y": 0.56, "size": 0.075},
                {"field": "kickoff", "y": 0.72, "size": 0.04},
                {"brand": "name", "y": 0.91, "size": 0.04, "color": "bg"},
            ],
        },
    },
    {
        "slug": "comparison_v1", "name": "Head to head comparison", "category": "comparison",
        "field_schema": {"fields": {
            "left": {"type": "string", "required": True, "max_length": 40},
            "right": {"type": "string", "required": True, "max_length": 40},
            "metric": {"type": "string", "required": True, "max_length": 40},
            "left_value": {"type": "string", "required": True, "max_length": 12},
            "right_value": {"type": "string", "required": True, "max_length": 12},
        }},
        "render_config": {
            "ratios": RATIOS,
            "html": _tmpl("<div class='wrap'><div class='tag'>{{f.metric}}</div>"
                          "<div class='mid'>{{f.left}} {{f.left_value}}</div><div class='big'>vs</div>"
                          "<div class='mid'>{{f.right}} {{f.right_value}}</div></div>"),
            "layout": [
                {"field": "metric", "y": 0.12, "size": 0.05, "color": "accent"},
                {"text": "{left}  {left_value}", "y": 0.32, "size": 0.07},
                {"text": "vs", "y": 0.45, "size": 0.07, "color": "accent"},
                {"text": "{right}  {right_value}", "y": 0.58, "size": 0.07},
                {"brand": "name", "y": 0.91, "size": 0.04, "color": "bg"},
            ],
        },
    },
]


def _variant(base_slug: str, slug: str, name: str) -> dict:
    """A SportFlux design sharing a classic template's fields (the look is drawn in Studio)."""
    base = next(t for t in DEFAULT_TEMPLATES if t["slug"] == base_slug)
    return {**base, "slug": slug, "name": name}


DEFAULT_TEMPLATES += [
    _variant("full_time_v1", "sf_result_v1", "SportFlux · Full time"),
    _variant("news_v1", "sf_breaking_v1", "SportFlux · Breaking news"),
    _variant("transfer_v1", "sf_transfer_v1", "SportFlux · Transfer"),
    _variant("preview_v1", "sf_matchday_v1", "SportFlux · Matchday"),
    {
        "slug": "sf_quote_v1", "name": "SportFlux · Quote", "category": "quote",
        "field_schema": {"fields": {
            "quote": {"type": "string", "required": True, "max_length": 170},
            "speaker": {"type": "string", "required": True, "max_length": 32},
            "role": {"type": "string", "required": False, "max_length": 50},
            "source": {"type": "string", "required": False, "max_length": 60},
        }},
        "render_config": {
            "ratios": RATIOS,
            "html": _tmpl("<div class='wrap'><div class='big' style='font-size:{{(height*0.06)|int}}px'>"
                          "“{{f.quote}}”</div><div class='tag'>{{f.speaker}}</div>"
                          "<div class='mid' style='font-size:{{(height*0.03)|int}}px'>{{f.role or ''}}</div></div>"),
            "layout": [
                {"field": "quote", "y": 0.22, "size": 0.06, "max_lines": 6},
                {"field": "speaker", "y": 0.72, "size": 0.045, "color": "accent"},
                {"brand": "name", "y": 0.91, "size": 0.04, "color": "bg"},
            ],
        },
    },
    {
        "slug": "sf_stat_v1", "name": "SportFlux · Big stat", "category": "stat",
        "field_schema": {"fields": {
            "subject": {"type": "string", "required": True, "max_length": 32},
            "stat": {"type": "string", "required": True, "max_length": 7},
            "statLabel": {"type": "string", "required": True, "max_length": 40},
            "context": {"type": "string", "required": False, "max_length": 140},
            "source": {"type": "string", "required": False, "max_length": 60},
        }},
        "render_config": {
            "ratios": RATIOS,
            "html": _tmpl("<div class='wrap'><div class='mid'>{{f.subject}}</div><div class='big' "
                          "style='font-size:{{(height*0.25)|int}}px'>{{f.stat}}</div>"
                          "<div class='tag'>{{f.statLabel}}</div></div>"),
            "layout": [
                {"field": "subject", "y": 0.18, "size": 0.06},
                {"field": "stat", "y": 0.32, "size": 0.25},
                {"field": "statLabel", "y": 0.66, "size": 0.05, "color": "accent"},
                {"brand": "name", "y": 0.91, "size": 0.04, "color": "bg"},
            ],
        },
    },
]

DEFAULT_TEMPLATES.append({
    "slug": "sf_roundup_v1", "name": "SportFlux · Results roundup", "category": "roundup",
    "field_schema": {"fields": {
        "title": {"type": "string", "required": False, "max_length": 24},
        "competition": {"type": "string", "required": False, "max_length": 40},
        "date": {"type": "string", "required": False, "max_length": 20},
        **{f"g{i}": {"type": "string", "required": i <= 2, "max_length": 48} for i in range(1, 9)},
    }},
    "render_config": {
        "ratios": RATIOS,
        "html": _tmpl("<div class='wrap'><div class='tag'>{{f.title or 'RESULTS'}}</div>"
                      "{% for k in ['g1','g2','g3','g4','g5','g6','g7','g8'] %}{% if f[k] %}"
                      "<div class='mid' style='font-size:{{(height*0.04)|int}}px'>{{f[k]}}</div>"
                      "{% endif %}{% endfor %}</div>"),
        "layout": [
            {"field": "title", "y": 0.1, "size": 0.05, "color": "accent"},
            *[{"field": f"g{i}", "y": 0.2 + 0.08 * (i - 1), "size": 0.04} for i in range(1, 9)],
            {"brand": "name", "y": 0.91, "size": 0.04, "color": "bg"},
        ],
    },
})
