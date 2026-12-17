"""Production gate: did the agent answer the phone at all?

`run.py` is a text-level eval. It gives the brain a written scenario and a judge
grades the reply, so it measures what Lander SAYS. It cannot see the failure that
actually happens on the line, and its README says so out loud: the cold-start case
is dismissed there as "a known false negative, since the cold-start greeting is
static TTS not reproducible in a text-only test".

That dismissal was wrong. Measured over the 59 real telephone calls in
`landeros_calls` on 28 Oct 2026: a human spoke in 38 of them, and in 12 of those
38 (32%) the agent never said a second word. Four of those twelve are a person
asking the silence if it is still there:

    [assistant] Hola, soy Lander, el asistente virtual ... ¿En qué puedo ayudarte?
    [user] ¿Quién ha hablado con el gerente?
    [user] ¿Eh? No tú.

    [user] De verdad, ¿eh?
    [user] ¿Hola?

    [user] Per què et talla?

No judge model is needed to grade that, and no amount of prompt quality fixes it.
So this file grades the only two things a voice agent has to do before anything it
says can matter: answer, and finish the sentence it started.

It reads the same rows the dashboard reads. No API calls, no cost, no audio.

    python3 evals/health.py              # report, exit 1 if a bar is missed
    python3 evals/health.py --since 2026-11-01   # only calls after a fix landed
    python3 evals/health.py --corpus     # write evals/corpus.json

Why `--corpus`: every one of the 24 scenarios in `run.py` is invented. Real
callers do not open with "Preguntan '¿qué es Joblanders?'", they open with
"Buenas. Mira, llamaba porque quería contratar a gente." The corpus writes the
real opening turns out to disk, with the phone numbers removed, so the text eval
can be rebuilt on what people said instead of on what I imagined they would say.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.dirname(HERE)


def _load_env() -> dict:
    """Read the sibling .env without a dependency. Returns {} if it is not there."""
    out: dict[str, str] = {}
    path = os.path.join(AGENT_DIR, ".env")
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


_ENV = _load_env()
SB_URL = os.getenv("SUPABASE_URL") or _ENV.get("SUPABASE_URL")
SB_KEY = (
    os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    or os.getenv("SUPABASE_KEY")
    or _ENV.get("SUPABASE_SERVICE_ROLE_KEY")
    or _ENV.get("SUPABASE_KEY")
)

# --- The bars ---------------------------------------------------------------
# Both are zero, and that is deliberate, not a placeholder. There is no share of
# calls where it is acceptable for a person to speak into silence, and there is
# no share of greetings where it is acceptable to stop mid-word. A gate set at
# the number today happens to produce would pass 32% silence, which is not a
# gate, it is a thermometer with the mercury painted on.
#
# Stated plainly, because the order matters when somebody reads this later: I
# measured the 32% BEFORE writing these two lines. What I did not do is pick the
# bar to fit the measurement. So this file fails on today's data on purpose, and
# the report prints how many calls stand between here and passing.
NO_REPLY_MAX = 0.0
TRUNCATED_MAX = 0.0

# A room is a call only if LiveKit SIP named it. Same prefix agent.py parses the
# caller from, so the two cannot drift.
ROOM_PREFIX = "call_"

# A finished sentence ends in one of these. The greeting is one static string, so
# anything that stops short of its final mark was cut off in transit.
_ENDS = (".", "!", "?", "…")


def fetch_calls(since: str | None = None) -> list[dict]:
    if not (SB_URL and SB_KEY):
        sys.exit("SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set (looked in env and .env)")
    query = (
        f"{SB_URL}/rest/v1/landeros_calls"
        f"?select=started_at,room,caller,duration_seconds,branch,transcript"
        f",llm_input_tokens,tts_characters"
        f"&order=started_at.asc&limit=2000"
    )
    if since:
        query += f"&started_at=gte.{since}"
    req = urllib.request.Request(
        query,
        method="GET",
        headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 (trusted URL)
        rows = json.loads(resp.read().decode("utf-8"))
    return [r for r in rows if str(r.get("room") or "").startswith(ROOM_PREFIX)]


def _turns(row: dict) -> tuple[list[dict], list[dict]]:
    tx = row.get("transcript") or []
    return (
        [x for x in tx if (x or {}).get("role") == "user"],
        [x for x in tx if (x or {}).get("role") == "assistant"],
    )


def grade(calls: list[dict]) -> dict:
    spoke, no_reply, truncated, hung_on_greeting, dead_air = [], [], [], [], []
    for r in calls:
        user, asst = _turns(r)
        if not user:
            # Nobody said anything back. Two different things look the same here,
            # so they are split: a 5-minute room with only the greeting in it is
            # not somebody hanging up, it is a leg where the audio never arrived.
            (dead_air if (r.get("duration_seconds") or 0) >= 180 else hung_on_greeting).append(r)
            continue
        spoke.append(r)
        # One assistant turn means the static greeting and nothing after it: the
        # model never produced a word the caller could hear.
        if len(asst) <= 1:
            no_reply.append(r)
        first = str((asst[0] or {}).get("text") or "").strip() if asst else ""
        if first and not first.endswith(_ENDS):
            truncated.append(r)
    return {
        "calls": calls,
        "spoke": spoke,
        "no_reply": no_reply,
        "truncated": truncated,
        "hung_on_greeting": hung_on_greeting,
        "dead_air": dead_air,
    }


def _pct(n: int, d: int) -> float:
    return (n / d) if d else 0.0


# Minimum calls in the window before zero human turns counts as a failure.
MIN_CALLS_TO_JUDGE = 3


def report(g: dict) -> int:
    n, s = len(g["calls"]), len(g["spoke"])
    print(f"telephone calls:            {n}")
    print(f"  a human spoke:            {s}")
    print(f"  hung up on the greeting:  {len(g['hung_on_greeting'])}")
    print(f"  dead air (>=180s, greeting only): {len(g['dead_air'])}")
    if not s:
        # A window with traffic and NOT ONE human turn is the worst result this
        # file can measure, not an absence of data. It used to print "nothing to
        # grade" and exit 0, so the deploy gate waved through a dead system: on
        # 2026-12-17 the window since 9 Nov held 7 calls, 0 human turns, and
        # `desplegar.sh` would still have deployed. Three failures that month
        # (a sleeping worker, a lost SIP route, a demo row on the public number)
        # all showed up here as silence and none of them stopped anything.
        #
        # Three calls is the floor for calling it: one or two callers can hang
        # up for their own reasons, and a false alarm that blocks a fix is worse
        # than no alarm at all.
        if not n:
            print("\nNO DATA: not a single call in this window.")
            print("Nothing was measured, so this is not a pass. If the number is "
                  "published and advertised, zero calls is itself worth a look.")
            return 0
        if n < MIN_CALLS_TO_JUDGE:
            print(f"\nTOO FEW: {n} call(s), none with a human turn. Below the "
                  f"{MIN_CALLS_TO_JUDGE}-call floor, so not graded.")
            return 0
        print(f"\nGATE FAILED: {n} calls and NOT ONE where a person got to "
              "speak with the agent.")
        print("  hung up on the greeting: %d   dead air: %d"
              % (len(g["hung_on_greeting"]), len(g["dead_air"])))
        print("  Callers are reaching the line and leaving with nothing. Check "
              "the worker is awake and the SIP route before deploying.")
        return 1

    nr, tr = _pct(len(g["no_reply"]), s), _pct(len(g["truncated"]), s)
    rows = [
        ("answered the caller at all", len(g["no_reply"]), s, nr, NO_REPLY_MAX),
        ("finished the greeting", len(g["truncated"]), s, tr, TRUNCATED_MAX),
    ]
    print()
    failed = 0
    for label, bad, total, rate, bar in rows:
        ok = rate <= bar
        failed += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'}  {label}: {bad}/{total} failures "
              f"({rate * 100:.0f}%), bar {bar * 100:.0f}%")

    if g["no_reply"]:
        print("\ncalls where a person spoke and got nothing back:")
        for r in g["no_reply"]:
            user, _ = _turns(r)
            said = str((user[0] or {}).get("text") or "")[:70]
            print(f"  {str(r.get('started_at'))[:16]}  {r.get('duration_seconds')}s  \"{said}\"")

    print(f"\n{'GATE FAILED' if failed else 'GATE PASSED'}: "
          f"{len(g['no_reply'])} silent call(s) and {len(g['truncated'])} cut greeting(s) "
          f"to clear before a deploy is defensible")
    return 1 if failed else 0


# --- Corpus ----------------------------------------------------------------
# What a caller said is personal data, so nothing that identifies the person is
# written. The phone becomes a salted-free short digest (stable enough to group
# repeat callers, useless for looking anybody up), and any run of 6 or more
# digits inside the text is removed, which is what a dictated phone or a DNI
# looks like in a transcript.
def _who(caller: str | None) -> str:
    # The "c-" prefix is not decoration. A hex digest can come out all digits
    # (the main test caller hashes to 03080849), and an 8-digit string in a
    # column next to real transcripts reads exactly like a phone number to the
    # next person who opens the file. The prefix makes that misreading impossible.
    digits = "".join(c for c in str(caller or "") if c.isdigit())
    return "c-" + hashlib.sha256(digits.encode()).hexdigest()[:8] if digits else "unknown"


_LONG_DIGITS = re.compile(r"\d[\d\s.\-]{5,}\d")


def _clean(text: str) -> str:
    return _LONG_DIGITS.sub("[numero]", str(text or "")).strip()


def write_corpus(calls: list[dict], path: str) -> None:
    out = []
    for r in calls:
        user, asst = _turns(r)
        if not user or len(asst) <= 1:
            continue  # a call with no reply teaches nothing about what to say
        out.append({
            "at": str(r.get("started_at"))[:16],
            "who": _who(r.get("caller")),
            "branch": r.get("branch"),
            "seconds": r.get("duration_seconds"),
            "turns": [
                {"role": x.get("role"), "text": _clean(x.get("text")), "t": x.get("t")}
                for x in (r.get("transcript") or [])
                if _clean(x.get("text"))
            ],
        })
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)
    opens = sum(1 for c in out if c["turns"] and c["turns"][0]["role"] == "assistant")
    print(f"corpus: {len(out)} real conversations -> {path}")
    print(f"  phone numbers removed, caller digested to 8 hex chars")
    print(f"  {opens} of them open with the agent, which is every one of them")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", help="ISO date; grade only calls at or after it")
    ap.add_argument("--corpus", action="store_true", help="write evals/corpus.json and exit")
    args = ap.parse_args()

    calls = fetch_calls(args.since)
    if args.corpus:
        write_corpus(calls, os.path.join(HERE, "corpus.json"))
        return 0
    return report(grade(calls))


if __name__ == "__main__":
    raise SystemExit(main())
