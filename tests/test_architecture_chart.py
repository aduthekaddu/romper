from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_architecture_embeds_the_checked_chart():
    chart = (ROOT / "docs" / "models" / "chart.mmd").read_text()
    page = (ROOT / "ARCHITECTURE.md").read_text()
    assert chart.strip() in page
