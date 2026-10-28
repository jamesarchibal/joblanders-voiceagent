# Lander evals — text-level regression harness

Run this **before every `lk agent deploy`**. It exercises Lander's real brain
(same `system_es.md` prompt + directory/caller blocks + tools + `knowledge.py`,
same model) over the scenarios saved in the dashboard's **LanderOS → Evals** tab,
and grades each with a strong judge model. No audio, no phone, no dialling —
~30s, a few cents.

```bash
python3 evals/run.py
```

Needs `ANTHROPIC_API_KEY` in `.env` and the Supabase creds from the dashboard's
`.env.local` (auto-read from the sibling `joblanders-dashboard/`, or pass
`SUPABASE_URL` / `SUPABASE_SERVICE_ROLE_KEY` as env vars).

Gate: if it drops below your bar, **don't deploy** — fix the prompt first.
The scenarios themselves are edited in the Evals tab (persisted to Supabase),
not here. There are 24 of them today, not the 13 this file used to claim.

## Two things this harness cannot see

**1. Whether the agent answered at all.** This file used to wave the
`open-instant` case through as "a known false negative, since the cold-start
greeting is static TTS not reproducible in a text-only test". That was the wrong
call. Over the 59 real telephone calls logged up to 28 Oct 2026, a human spoke in
38, and in 12 of those 38 the agent never said a second word. The caller gets the
greeting, answers it, and hears nothing. A judge model grading written replies
cannot see it, because in a text test the reply always arrives.

That is what `health.py` is for. It reads `landeros_calls` and grades the two
things that have to work before anything Lander says can matter: it answered, and
it finished the greeting it started. No API calls, no cost.

```bash
python3 evals/health.py                      # report, exit 1 if a bar is missed
python3 evals/health.py --since 2026-11-01   # only calls after a fix landed
```

**2. What people actually say.** All 24 scenarios here are invented, and real
callers do not open the way I guessed they would. `python3 evals/health.py
--corpus` writes `corpus.json`: the 26 real conversations, 312 turns, phone
numbers stripped and the caller reduced to a digest. Worth reading before writing
the next scenario. Beware that 18 of the 26 are James's own test phone, so it is a
grounding, not a sample.

## One scenario contradicts the prompt

Case 19 (`Venta joblanders.ai`, price) expects "El precio lo cierra Comercial".
Both `prompts/role_ventas_es.md` and `knowledge.py` say the opposite: Lander IS
the salesperson and must never defer to a colleague. So a correct answer fails
that case. Fix the scenario, not the agent.
