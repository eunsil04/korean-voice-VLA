"""Test stub of /mnt/ssd/Qwen/command_match.py: same interface, no models, no GPU."""
import sys

import torch

COMMANDS = [
    "Put the barley tea bottle in the box",
    "Put the cola can in the box",
    "Put all the chocolate bars in the upper drawer",
    "Put all the chocolate bars in the lower drawer",
    "Put the gum bottle in the box",
    "Put the pencil case in the box",
    "Put the tape in the box",
]
RETRY_MSG = "다시 한 번 말씀해주세요"
KEYWORDS = ["보리차", "콜라", "위", "아래", "껌", "필통", "테이프"]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


class _Out:
    def __init__(self, logits):
        self.logits = logits


class _LLM(torch.nn.Module):
    def forward(self, scores):
        return _Out(scores.view(1, 1, -1))


class CommandMatcher:
    def __init__(self, need_asr=True):
        self.llm = _LLM()
        self.digit_ids = list(range(8))

    def transcribe(self, wav):
        return "보리차를 상자에 넣어줘" if len(wav) else ""

    def match(self, ko):
        scores = torch.full((8,), -5.0)
        hit = next((i for i, k in enumerate(KEYWORDS) if k in ko), None)
        scores[0 if hit is None else hit + 1] = 5.0
        self.llm(scores)
        if hit is None:
            return None, 0.0, "LLM: not a listed command"
        return COMMANDS[hit], 0.99, ""
