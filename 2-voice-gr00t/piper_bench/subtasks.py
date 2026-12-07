"""Operator-selected training instructions and the per-trial command channel."""

import contextlib
import fcntl
import json
import time

from common import TASKS, profile, read, save

# Button texts belong to the sub_task experiment, whichever profile imports this module.
INSTRUCTIONS = profile("subtask").root / "instructions.json"


def training_instructions(main):
    if main not in TASKS:
        raise ValueError(f"알 수 없는 메인 작업 {main}")
    if main == "Put all the chocolate bars in the drawer":
        return {
            label: [
                f"open the {drawer} drawer",
                "pick up a chocolate bar",
                f"put the chocolate bar in the {drawer} drawer",
                f"close the {drawer} drawer",
            ]
            for label, drawer in (("위 서랍", "top"), ("아래 서랍", "bottom"))
        }
    item = main.removeprefix("Put the ").removesuffix(" in the box")
    choices = [f"pick up the {item}", main.lower()]
    if item != "tape":
        choices.append("move the arm away from the box")
    return {"상자": choices}


def instructions(main):
    groups = training_instructions(main)
    path = INSTRUCTIONS
    overrides = read(path).get(main, {}) if path.exists() else {}
    for group, choices in groups.items():
        saved = overrides.get(group)
        if isinstance(saved, list) and len(saved) == len(choices) and all(isinstance(s, str) and s.strip() for s in saved):
            groups[group] = saved
    return groups


def save_instructions(main, groups):
    path = INSTRUCTIONS
    saved = read(path) if path.exists() else {}
    saved[main] = groups
    save(path, saved)


@contextlib.contextmanager
def instruction_lock(run, exclusive=False):
    # Accept a selection between hardware sends, never partway through one.
    with (run / "instruction.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


def select(run, seq, text):
    item = {"seq": seq, "text": text, "time_unix_ms": time.time_ns() // 1_000_000}
    with instruction_lock(run, exclusive=True):
        save(run / "instruction.json", item)
    with (run / "selections.jsonl").open("a", encoding="utf-8") as out:
        print(json.dumps(item, ensure_ascii=False), file=out)


def monitor_selections(stream, run, choices):
    seq = 0
    try:
        for line in stream:
            if line.strip() == "stop":
                break
            command = json.loads(line)
            if command.get("op") != "select" or command.get("text") not in choices or command.get("seq") != seq + 1:
                raise ValueError("하위 지시 선택을 확인할 수 없습니다.")
            seq += 1
            select(run, seq, command["text"])
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        print(f"수동 지시 입력 중단 · {exc}", flush=True)
    finally:
        (run / "stop").touch()
