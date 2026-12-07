"""Describe a GR00T instruction for display: task type, target object, destination.

Only the instruction string the system actually sends to GR00T is used. The seven known
instructions (/mnt/ssd/voice-gr00t/piper_bench/common.py TASKS == /mnt/ssd/Qwen/command_match.py
COMMANDS) are mapped exactly; anything else is parsed from its "Put … in the …" wording.
"""

import re

PICK_PLACE = {"key": "pick_place", "en": "Pick & Place", "ko": "집어서 옮기기"}
DRAWER = {"key": "drawer", "en": "Drawer Manipulation", "ko": "서랍 정리"}

OBJECTS = {
    "barley tea bottle": ("Barley Tea", "보리차", "bottle"),
    "cola can": ("Cola", "콜라", "can"),
    "chocolate bars": ("Chocolate Bars", "초콜릿", "chocolate"),
    "gum bottle": ("Gum Bottle", "껌통", "gum"),
    "pencil case": ("Pencil Case", "필통", "pencil"),
    "tape": ("Tape", "테이프", "tape"),
}
PLACES = {
    "box": ("Box", "상자", "box"),
    "upper drawer": ("Upper Drawer", "위 서랍", "drawer"),
    "lower drawer": ("Lower Drawer", "아래 서랍", "drawer"),
}

_PATTERN = re.compile(r"^\s*put\s+(?:all\s+)?(?:the\s+)?(?P<obj>.+?)\s+(?:in|into)\s+(?:the\s+)?(?P<place>.+?)\s*\.?\s*$",
                      re.IGNORECASE)


def describe(instruction):
    """Return {task, object, destination} for an instruction, or None if it is empty."""
    if not instruction:
        return None
    match = _PATTERN.match(instruction)
    if not match:
        return {"task": None, "object": None, "destination": None, "parsed": False}
    obj_text = match["obj"].lower()
    place_text = match["place"].lower()
    obj = OBJECTS.get(obj_text)
    place = PLACES.get(place_text)
    task = DRAWER if "drawer" in place_text else PICK_PLACE
    return {
        "task": task,
        "object": {"en": obj[0], "ko": obj[1], "icon": obj[2]} if obj
        else {"en": match["obj"], "ko": None, "icon": "object"},
        "destination": {"en": place[0], "ko": place[1], "icon": place[2]} if place
        else {"en": match["place"], "ko": None, "icon": "drawer" if "drawer" in place_text else "box"},
        "parsed": True,
    }
