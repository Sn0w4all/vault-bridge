import json

from vault_bridge.canvas_text import canvas_to_md


def test_canvas_groups_cards_and_edges():
    data = {
        "nodes": [
            {"id": "g", "type": "group", "label": "План", "x": 0, "y": 0, "width": 500, "height": 500},
            {"id": "a", "type": "text", "text": "# Шаг 1\nсделать", "x": 10, "y": 10, "width": 100, "height": 50},
            {"id": "b", "type": "file", "file": "Work/Spec.md", "x": 10, "y": 100, "width": 100, "height": 50},
            {"id": "c", "type": "link", "url": "https://x.io", "x": 900, "y": 0, "width": 100, "height": 50},
        ],
        "edges": [{"id": "e", "fromNode": "a", "toNode": "b", "label": "потом"}],
    }
    md = canvas_to_md(json.dumps(data))
    assert md.index("🔗 https://x.io") < md.index("## План")
    assert "# Шаг 1\nсделать" in md and "📄 [[Work/Spec.md]]" in md
    assert "- Шаг 1 → Spec (потом)" in md


def test_empty_canvas():
    assert canvas_to_md("{}") == "(пустой канвас)"
