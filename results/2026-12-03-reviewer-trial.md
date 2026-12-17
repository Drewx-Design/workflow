# Comparing a possible reviewer

[Back to the setup](../compound-engineering/README.md) · [Other usage and experiment notes](README.md)

I built a blind trial to decide whether Gemini 4 Neon adds useful judgment beside GLM. The method below was recorded on December 3 while the trial was still sealed; the [December 6 outcome](#december-6-outcome) records the resulting decision and retirement of the trial machinery.

## What the comparison holds constant

Both models receive the same bounded packet for the same role: reviewing a change, challenging a premise, proposing approaches, or finding contradictory instructions. Historical replay cases include an answer key identifying the target defect and whether it is visible in the supplied material.

The trial keeps its GLM arm on 5.3 even though my working reviewer has moved to 5.4. That preserves the comparison's chosen baseline. Requested settings are recorded; they do not by themselves attest which model a service actually used.

## What counts as useful

The trial stores responses separately from the working review. Sealed answers do not enter implementation decisions, review verdicts, plans, or PRs during the trial.

A mechanical checker first tests whether cited passages exist and are correctly located. A separate judge sees anonymous arms A and B and decides whether each finding is useful, real but not useful, or unsupported. It also identifies overlap between the arms. For replay cases, it records whether each arm found the target defect or another real problem. Style and answer length are not quality criteria.

The per-role scorecard supports a keep-or-remove decision. A model could help with premise review without earning a role in every review. Operational failures such as timeouts and rate limits are recorded separately from finding quality, so a failed call does not become evidence of a weak judgment.

## Borrowing the method

1. Name the decision the comparison will settle and the role being tested.
2. Give both candidates the same evidence and keep the baseline fixed for that comparison.
3. Check cited evidence before judging how useful the finding is.
4. Judge anonymous answers, record duplicate findings, and separate failed calls from completed answers.
5. Decide which role to retain from the results, then retire the experiment when it has answered its question.

## December 6 outcome

On December 6, the blind comparison ended with Gemini 4 Neon clearly ahead of GLM on code review: the anonymous judge preferred Neon 30–2, and Neon invented under 1% of cited claims compared to GLM's 25–30%.

Separating operational failures from finding quality proved essential. Neon failed roughly 12% of calls (29 of 245 trial arms), and 10 of the 12 runs GLM won were Neon failures (7) or empty answers (3).

I promoted Neon to a standing high-risk reviewer — covering final review of irreversible-set code before Ready, frozen Durable plans beside GLM, debug escalations after two falsified hypotheses, and a weekly contradiction sweep of the global instructions — while GLM keeps routine volume and acts as the recorded fallback. An empty or failed Neon response counts as a failed review, never a clean one: retry once, then substitute GLM and record it. The same change retired about 3,000 lines of trial replay, claim-checking, runner, and scorecard machinery once the decision was settled.

The method and December 6 decision were checked against private configuration revision `a5ee88b`. This public note contains no raw trial responses, project packets, or private code excerpts.
