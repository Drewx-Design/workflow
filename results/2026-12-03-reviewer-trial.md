# Comparing a possible reviewer

[Back to the setup](../compound-engineering/README.md) · [Other usage and experiment notes](README.md)

I built a blind trial to decide whether Gemini 4 Neon adds useful judgment beside GLM. This December 3 note describes the implemented evaluation method. It publishes no winner, current score, or claim that the trial has completed.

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

The tooling and method were checked against private configuration revision `6f9cebf`. This public note contains no trial responses, project packets, or private evaluation results.
