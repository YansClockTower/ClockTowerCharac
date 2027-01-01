import json
import logging
from datetime import date
from pathlib import Path

THEME_FILE = Path(__file__).resolve().parents[3] / "holiday_themes.json"
THEMES = {
    "元旦": "new-year",
    "春节": "spring-festival",
    "交大校庆": "sjtu-anniversary",
    "五一": "labor-day",
    "端午节": "dragon-boat",
    "中秋节": "mid-autumn",
    "国庆节": "national-day",
    "万圣节": "halloween",
    "圣诞节": "christmas",
}


def browse_theme(today, preview=None):
    if preview == "default":
        return None
    if preview in THEMES.values():
        return preview
    try:
        schedule = json.loads(THEME_FILE.read_text(encoding="utf-8"))
        for entry in schedule:
            start = date.fromisoformat(entry["开始"])
            end = date.fromisoformat(entry["结束"])
            if start <= today <= end:
                return THEMES[entry["节日"]]
    except (OSError, ValueError, KeyError, TypeError):
        logging.exception("活动板节日主题配置有误，使用默认样式")
    return None
