# Evaluation data

All of it is synthetic, written by the project author. **None of it is real customer data and none of it measures
real-world accuracy.**

| File | What it is | How it was made | What it may be used for |
|---|---|---|---|
| 300 sample chats (`eval/run_eval.py`) | scripted end-to-end chats | template-generated from the problem statement's flows | regression |
| `development.json` | scenarios and labelled utterances | hand-written while improving the rules | developing and regression |
| `holdout.json` | the first held-out set | written before the rules it first measured; its failures have since been read | regression only |
| `holdout_v2.json` | second held-out set | written before the refusal/confirmation rules, run after they were frozen; same author wrote both | a weak check, not independent |
| `adversarial.json` | injection, out-of-domain, noise and look-alike consent | written to break the consent rules; failures were then fixed | safety regression (no writes) |

Rules: never tune against a holdout; when its failures have been read, treat it as a regression set and write a new one.
A credible accuracy figure needs transcripts collected and labelled by someone other than the rule author.
