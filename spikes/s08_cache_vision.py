"""Spike 8 (A#10): prompt-cache hit rate through OpenRouter, with and without explicit
cache_control on the stable prefix. Spike 14: vision models answer a yes/no rubric
about a screenshot as structured output.
"""

import base64
import struct
import time
import zlib

from langchain.agents import create_agent
from langchain.agents.structured_output import ToolStrategy
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from _real import METER, model

# ~6k tokens of stable prefix (Anthropic needs a minimum length before it caches)
PREFIX = "\n".join(f"Rule {i}: generated apps must keep authorization checks server-side, scoped to the session user, for resource type R{i}." for i in range(260))
print(f"prefix chars={len(PREFIX)}")


def run(name, marked, n=3):
    m = model(name, temperature=0, max_tokens=20)
    sys_content = [{"type": "text", "text": PREFIX, **({"cache_control": {"type": "ephemeral"}} if marked else {})}]
    start = len(METER.rows)
    for i in range(n):
        m.invoke([SystemMessage(content=sys_content), HumanMessage(content=f"Reply with the number {i}.")])
        time.sleep(1)
    rows = METER.rows[start:]
    print(f"[{name} cache_control={marked}] " + " | ".join(f"in={r['in']} cached={r['cached']}" for r in rows))
    later = rows[1:]
    return sum(r["cached"] for r in later) / max(1, sum(r["in"] for r in later))


results = {}
hit_plain = run("anthropic/claude-haiku-5.5", marked=False)
hit_marked = run("anthropic/claude-haiku-5.5", marked=True)
hit_ds = run("deepseek/deepseek-v4-flash", marked=False)
print(f"hit rates after first call: haiku plain={hit_plain:.0%} haiku marked={hit_marked:.0%} deepseek={hit_ds:.0%}")
results["haiku caches with explicit cache_control"] = hit_marked > 0.8
results["deepseek caches automatically"] = hit_ds > 0.5


# ---- spike 14: a 200x100 PNG, left half red, right half white, no text
def png(w=200, h=100):
    row = lambda: b"\x00" + b"".join(b"\xff\x00\x00" if x < w // 2 else b"\xff\xff\xff" for x in range(w))
    raw = b"".join(row() for _ in range(h))
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class Rubric(BaseModel):
    left_half_is_red: bool
    right_half_is_blue: bool
    contains_any_text: bool


img = base64.b64encode(png()).decode()
for name in ("anthropic/claude-haiku-5.5", "google/gemini-3.6-flash"):
    try:
        agent = create_agent(model=model(name, temperature=0, max_tokens=800), tools=[], response_format=ToolStrategy(Rubric))
        msg = HumanMessage(content=[
            {"type": "text", "text": "Answer each rubric item about this screenshot strictly yes/no."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}"}},
        ])
        r = agent.invoke({"messages": [msg]})["structured_response"]
        ok = r.left_half_is_red and not r.right_half_is_blue and not r.contains_any_text
        print(f"[{name}] {r.model_dump()} ok={ok}")
    except Exception as e:
        ok = False
        print(f"[{name}] ERROR {type(e).__name__}: {str(e)[:200]}")
    results[f"{name}: vision rubric correct"] = ok

for r in METER.rows:
    print(f"  {r['model']:<40} in={r['in']:>6} cached={r['cached']:>6} out={r['out']:>4} ${r['usd']:.5f}")
print(f"TOTAL ${METER.total:.4f}")
for k, ok in results.items():
    print(("PASS" if ok else "FAIL"), k)
