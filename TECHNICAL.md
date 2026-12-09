# A tool-using LLM agent for nutrition tracking in Turkish

**Diet Tracking App technical report** · Buğra Güçlü 

The product itself is described in [README.md](README.md). The agent's source code is open in [agent/](agent) under the MIT License. The photo study summarised in Section 6.4 is reported in full in [PHOTO_EVALUATION.md](PHOTO_EVALUATION.md).

[Abstract](#abstract) · [1. Introduction](#1-introduction) · [2. System design](#2-system-design) · [3. Grounding](#3-grounding-nutrition-values) · [4. Guardrails](#4-guardrails) · [5. Evaluation method](#5-evaluation-method) · [6. Results](#6-results) · [7. The agent in use](#7-the-agent-in-use) · [8. Deployment](#8-deployment) · [9. Limitations](#9-limitations)

## Abstract

Diet Tracking App is a nutrition tracker whose AI coach is a tool-calling LLM agent: it changes the user's records directly instead of advising. This report describes the agent and evaluates three design decisions: nutrition values taken from a deterministic Turkish meal parser and a curated food database rather than from the model, honesty and data-integrity rules enforced in code after the model, and undo in place of confirmation. All measurements are small-scale and use synthetic users and approximate reference values. On 40 held-out Turkish meal descriptions, grounding reduced the median calorie error from 12.7 % (model alone) to 4.9 % (full pipeline) at 0.51 model calls per meal. In two runs of the live-model suite, 88 of 106 steps were fully correct, and no reply shown to the user claimed a change that was not made. On 245 real photographs of Turkish plates, a cumulative ladder that adds one change at a time to the photo pipeline finds three changes with measurable effect; together the changes name the dish on 7.8 points more plates and lower the mean calorie error by 6.6 points, while the model alone with a 29-word prompt was already close in typical accuracy. Production logs and targeted experiments were used to tune the agent and to reject three proposed additions.

## 1. Introduction

Logging meals by hand takes effort, and this project asks how much of that work a conversational agent can take over. The design treats three properties as requirements:

1. **It acts.** A request such as "kahvaltıdaki yumurta 3 taneydi" (breakfast had 3 eggs) should change the record, not produce instructions for the user to follow.
2. **Its numbers come from data.** On held-out texts the model alone missed the calorie value of a meal description by a median of 13 % (Section 6.1). Turkish descriptions also often use household measures ("1 çay bardağı", "yarım ekmek arası") that have to be converted to grams before they can be counted.
3. **It reports only what it did.** Before the check existed, 3 of 28 steps in an earlier version of the suite showed a reply claiming a change that no tool had made (Section 6.3). A reply like that, or a weight saved that the user never gave, leaves the record wrong without the user noticing.

The system addresses these with a division of labour: the model interprets language and chooses actions; code converts amounts, takes nutrient values from the database wherever it has a match, validates every write and checks every reply. Sections 2–4 describe the design, Section 5 the evaluation method, Section 6 the measured effect of each component, and Section 7 how the agent behaves with real traffic.

## 2. System design

### 2.1 Architecture

```mermaid
flowchart LR
  subgraph Device["Phone or desktop browser"]
    UI["React 19 PWA"]
  end
  UI -- "HTTPS · SSE stream" --> CAD["Caddy"] --> API["Django 5.2<br/>REST API · agent loop · tools"]
  API --> DB[("PostgreSQL 17")]
  WRK["Worker<br/>photo queue · scheduled tasks · memory scan"] --> DB
  API -- "chat with tool calling" --> NIM["NVIDIA NIM<br/>Nemotron 3.5 Super VL"]
  WRK -- "vision" --> VIS["Nemotron 3.5 Super VL<br/>fallback: Nemotron 3 Nano Omni"]
  API -. "optional route, off" .-> GW["Vercel AI Gateway"]
```

- The agent runs inside the Django process. Its tools call the same service layer as the REST endpoints, so a change made by the coach goes through the same validation as a change made in a form.
- Slow or scheduled work runs in a separate worker on a PostgreSQL-backed queue: photo analysis, the coach's scheduled tasks, and the scan that turns lasting facts into memory notes.
- Only the photos the user takes or selects are uploaded for analysis.

### 2.2 Agent loop

```mermaid
flowchart TD
  A["User message"] --> B["Context, rebuilt for every message:<br/>profile, targets, today, 14-day totals, notes"]
  B --> C{"Model round:<br/>tool calls?"}
  C -- "yes" --> D["Run up to 8 calls through the service layer<br/>validation · side effects · undo record"]
  D --> C
  C -- "no, but the text implies an action" --> F["Answer dropped; round asked again<br/>with tool_choice forced to the right tool"]
  F --> C
  C -- "final text" --> E{"Claims a change<br/>no tool made?"}
  E -- "yes" --> G["Rewritten once as text only;<br/>remaining claims cut"]
  E -- "no" --> H["Numbers checked against the records,<br/>re-read after this turn's changes"]
  G --> H
  H --> I["Streamed reply + one card per change, each with undo"]
```

*Table 1. Per-message budget.*

| Limit | Value |
|---|---|
| Model rounds | 6; the last may only write text |
| Tool calls answered per round | 8 |
| Changes per message | 8 |
| Calls to the same read tool | 4 |
| Deadline for all rounds, including retries | 80 s |

- **Streaming.** Replies stream over Server-Sent Events. The checked reply replaces the streamed text when the turn ends, so a sentence the checks correct can be visible briefly. If the page closes mid-turn, the server finishes and saves the turn, so a saved change keeps its card.
- **Failure after a change.** If the provider fails after a tool has saved something, the turn ends with a short reply naming the changes; the saved change is not reported as an error.
- **Sources.** A reply can link to the days and records it used.

**Worked example.** The message in the README's *Coach* screenshot, traced through the loop (simplified):

```mermaid
sequenceDiagram
  autonumber
  actor U as User
  participant S as Agent loop (Django)
  participant M as LLM
  participant T as Tools + database
  U->>S: "kahvaltıda 2 haşlanmış yumurta yedim, bu arada fıstık alerjim var"
  S->>M: rules + context as JSON data + 28 tool schemas + message
  M-->>S: log_meal(breakfast, "2 haşlanmış yumurta"), remember("Fıstık alerjisi var")
  S->>T: log_meal: parser + food database, meal saved with an undo record
  S->>T: remember: note's words checked against the message, note saved
  S->>M: tool results
  M-->>S: "2 haşlanmış yumurtanı kahvaltıya ekledim. Fıstık alerjinizi de not aldım…"
  S->>S: claim check and number check pass
  S-->>U: streamed reply + "Öğün kaydedildi" and "Not alındı" cards with undo
```

*Figure 1. The worked example in the app (left), the next message correcting it with `update_meal` (middle), and the two tasks of §2.5 (right).*

<table align="center">
  <tr>
    <td align="center" width="33%"><img src="assets/screens/coach.png" alt="The coach logging two boiled eggs for breakfast and noting a peanut allergy from one message, each change with an undo button"></td>
    <td align="center" width="33%"><img src="assets/screens/edit.png" alt="The coach changing the logged breakfast from 2 eggs to 3 and updating it from 155 to 232 kcal, with an undo button"></td>
    <td align="center" width="33%"><img src="assets/screens/tasks.png" alt="The Tasks panel: a weekly summary every Monday at 09:00, and an alert when calories go 20 % over the target"></td>
  </tr>
</table>

### 2.3 Context and memory

*Table 2. Context layers.*

| Layer | Lifetime | Contents |
|---|---|---|
| **Records** | Rebuilt for every message | Profile; daily targets and how they were computed (BMR, expenditure, deficit, pace, energy floor); today's totals and what is left; daily totals for 14 days; the last 7 days of meals; planned meals; 120 days of body measurements; saturated and trans fat against limits; animal and plant protein |
| **Conversation** | Today, or since the user started a new chat; at most 12 messages | Older days are not sent; the coach retrieves one with `get_chat` when the user refers to it |
| **Notes** | Until the user deletes them; at most 30 of 160 characters | Allergies, foods avoided, injuries, training and meal routines |

- **Day-scoped conversation.** Figures from earlier days ("800 kcal left") and meals since undone are stale by construction; current numbers enter the context only from the records and from this turn's tool results.
- **Notes instead of summaries.** A running summary would cost a model call per message and could drift without anyone noticing. Notes are explicit, auditable and deletable. A note is saved only when most of its words, and all of its numbers, appear in the user's own messages. Notes come from the `remember` tool or from a background scan after each message that proposes at most three facts; either way the note appears as a card that can be undone.
- **Excluded data.** The app does not put the user's name, email address or photos into the coach's context.
- **Size.** A model call carries about 12,500 input tokens, and a coach message takes 1.8 calls on average.

### 2.4 Tools and undo

28 tools are enabled in production; six more are switched off.

*Table 3. Production tools.*

| Read (11) | Write (17) |
|---|---|
| `get_day`, `get_history` (any period, back to the first record; long ones summed up by week, month or year), `find_food`, `get_saved_meals`, `get_goals`, `recommend_goal`, `get_chat`, `search_chat`, `list_tasks`, `read_attachment`, `get_app_link` | Meals: `log_meal`, `update_meal`, `delete_meal`, `repeat_meal`, `save_meal`<br>Profile and plan: `update_profile`, `set_goal`, `manage_goal`, `set_daily_targets`<br>Body: `add_measurement`, `delete_measurement`<br>Day and coach: `update_day`, `remember`, `forget`, `create_task`, `cancel_task`, `rename_coach` |

Each change runs in one transaction and records what it touched. One tap reverses it within 24 hours (10 minutes for a deleted meal). Undo is refused if the record has changed since, so it never overwrites a later edit.

Attachments (up to three per message) are handled by type: meal photos go through the photo pipeline; PDF, Word, text, Markdown and CSV files are read in 6,000-character pages, with their text marked as data.

### 2.5 Scheduled and conditional tasks

The coach can create its own recurring work, from a request ("her pazartesi 9'da haftalık özetimi gönder") or from a panel with templates.

- **Scheduled tasks** run daily, weekly or monthly at a set time in the user's timezone. The worker sends the task's prompt to the agent as if the user had written it.
- **Conditional tasks** compare one of today's totals (calories, protein, carbohydrates, fat or fiber) with its daily target, and speak when it is a set percentage above it, or below it from a set time on. They are checked every minute and speak at most once a day; if the model is unavailable, the message still carries the numbers.
- A task runs with the read-only tools only, because the user is not present to review or undo a change. A run missed by more than its window (3 hours for a daily task) is skipped rather than delivered late.

## 3. Grounding nutrition values

The model names foods and amounts; code turns them into grams and, wherever the database has a matching record, into nutrient values. An item without a match keeps the model's estimate and is marked as unverified. The coach's `log_meal` and the meal screen's "Koçun ile ekle" share this pipeline. A text that depends on personal context ("her zamanki kahvaltım") or on vague amounts ("biraz", "2-3") goes to the model with that context.

```mermaid
flowchart LR
  T["'2 yumurta, 1 dilim beyaz peynir,<br/>yarım ekmek arası köfte, 2 çay'"] --> P{"Turkish parser:<br/>every part read?"}
  P -- "yes, 2–5 ms" --> D[("Food database<br/>477 foods · 134 recipes<br/>22 household measures")]
  P -- "no" --> L["LLM names foods and grams<br/>JSON schema + one repair round"]
  L --> V["Verifier: each item matched to the database,<br/>confidence score, second round on disagreement,<br/>double-count guard"]
  V --> D
  D --> R["Draft in the user's own units:<br/>'1 dilim', '2 çay bardağı'"]
```

- **Parser.** Reads amounts before or after the food ("200 gr ıspanaklı börek", "ıspanaklı börek 200 gr"), number words ("iki yumurta bir muz"), fractions ("yarım kilo sarma") and household measures. When it reads every part of a text, no model call is made.
- **Database.** 477 foods centred on Turkish cuisine: 281 typical values, 42 from USDA, 134 computed from recipes and 20 from manufacturers, with 22 household measures. Daily targets use the Mifflin–St Jeor equation in code.
- **Verifier.** Matches each model item to a database record, scores confidence, asks a second round when the model and the database disagree, and folds a dish and its listed ingredients into one item so the same food is not counted twice.
- **Photos.** A meal can have up to three photos, and one Nemotron 3.5 Super VL call reads them together, followed by the same verifier and database lookup as text. Rice or pilaf that the model itself rates at confidence 0.5 or lower is dropped, since it is usually added out of habit (Section 6.4). Foods picked up piece by piece, such as skewers or slices, are counted, and their grams are the pieces times one piece. A request still open after 45 s is sent once more; in the photo queue, a second failure falls back to Nemotron 3 Nano Omni. A message that is only a meal photo is logged without a separate coach round.

## 4. Guardrails

The guardrails run in code after the model, so they do not depend on the model following its instructions. Several of them match words, so phrasing they do not cover can pass. They are covered by the coach's offline tests; Section 6.3 reports their measured effect.

1. **No invented values.** A write is refused if an age, weight, target or food does not appear in the user's own messages and was not proposed by the coach and accepted. Digits and Turkish number words both count, and "1,82 m" matches 182 cm. Past or other people's weights ("eskiden 80 kiloydum", "eşim 70 kilo") are not accepted as the user's current weight.
2. **No claim without an action.** A reply that implies an action without a tool call is dropped, and the round is asked again with `tool_choice` forced. A final reply that still claims a change no tool made is rewritten once as text only, and any remaining claim is cut. A second check catches a reply that names the wrong kind of change, such as "hedefini güncelledim" (I updated your goal) when only a meal was logged.
3. **Number verification.** "Remaining", "target" and "total" figures in a reply are compared with the records, re-read after the turn's changes. Matching is list-aware, and an uncertain match is flagged rather than rewritten.
4. **Destructive actions need explicit words.** Deleting a meal requires a word such as "sil" (delete), "yanlış" (wrong) or "yemedim" (I didn't eat it) in the user's message; forgetting a note requires one such as "artık" (no longer) or "unut" (forget).
5. **History as tool calls.** Earlier turns are replayed as the model's own tool calls and results, not as prose summaries, and a change since undone is marked as undone. Prose summaries of past actions invite the model to imitate actions in prose.
6. **Prompt-injection boundaries.** Meal names, notes and chat history may contain instructions. Context goes into the system message as JSON labelled as data, tool results return as data, and neither ever appears in the user role. Only the tools offered for that message can run, and only their declared fields pass. These boundaries narrow the risk but have not been tested with adversarial inputs.
7. **Health rules.** A suggestion that names a recorded allergen (tree nuts, peanuts, egg, milk, sesame, fish or soy, and listed dishes made from them) or a food that breaks gluten-free eating is replaced with a short explanation. Matching is by name against a fixed list. "Bugün hiçbir şey yemedin" (you ate nothing today) on a day without logged meals is replaced, since an empty log is not evidence of not eating. Daily calorie advice below 1,200 kcal is flagged.

## 5. Evaluation method

*Table 4. Evaluation instruments.*

| Instrument | Design |
|---|---|
| **Live-model suite** | 63 steps in 48 scenarios through the real chat endpoint, each scenario with a fresh synthetic user. The database is checked after every step, every HTTP attempt is recorded, and the raw model reply and the reply shown to the user are judged separately |
| **Offline replays** | Recorded model answers are run through older and newer versions of the code with the network blocked, so a code change is measured on identical model output and without quota |
| **Held-out meal texts** | 40 meal descriptions written and committed before any run and never used in development, with rough reference values set by hand from typical composition values, not from the app's database. Each text is read once by the model; the full pipeline then runs on that same answer |
| **Labelled cases** | 63 cases with planted wrong answers, run deterministically offline |
| **Field reports** | Every AI reply has a "Hata bildir" (report a problem) link; a confirmed report can be anonymised by hand and added as a case |
| **Production logs** | Each AI request is logged with its context, raw response, prompt version and timing; saved drafts are compared with what the user kept, giving a correction rate per prompt version |

**Metrics.** Calorie error is the absolute difference from a reference value, as a percentage of the reference. Latency is wall-clock time per message.

## 6. Results

### 6.1 Grounding

*Table 5. Ablation of the meal pipeline. 16 Turkish meal descriptions; 271 answers recorded from the earlier text model, replayed offline through each version of the code. The fixes in rows 2–5 were found on these texts, so the table is in-sample; Table 6 repeats the comparison on held-out texts.*

| Configuration | Median calorie error | Within ±20 % | Answers off by >50 % |
|---|---|---|---|
| Model alone (first answer) | 18.2 % | 53 % | 27 |
| + one retry with database feedback | 15.2 % | 64 % | 13 |
| + database fallback and double-count guard | 13.6 % | 66 % | 13 |
| + handling of generic names, sandwiches, dry vs. cooked food | 11.8 % | 71 % | 13 |
| + parser first | **6.1 %** | **83 %** | **4** |

*Table 6. Development and held-out texts on the live code and model, 3 runs each.*

| Set | Answers | Median calorie error, model alone → full pipeline | Within ±20 % | Off by >50 % | Parser read in full | Model calls per meal |
|---|---|---|---|---|---|---|
| Development (Table 5's 16 texts) | 47 | 13.7 % → 10.1 % | 64 % → 81 % | 5 → 0 | 10 of 16 | 0.51 |
| Held-out (40 new texts) | 119 | 12.7 % → **4.9 %** | 63 % → **79 %** | 9 → **2** | 27 of 40 | **0.51** |

- The held-out texts come out better than the development texts, so the parser was not fitted to the texts it was developed on.
- The gain comes from the parser. On the 27 held-out texts it reads in full, the error falls from 17.3 % to 4.7 % in 2–5 ms, with no model call; the model path takes a median of 15–17 s on the free tier. On the other 13 texts, the verifier does not improve on the model (11.0 % alone, 12.3 % verified).

*Table 7. Targeted changes to the parser and verifier.*

| Change | Measured on | Before | After |
|---|---|---|---|
| Double-count guard | 175 replayed meals | 22 meals counted an item twice (about +212 kcal each) | 0 |
| | live run | 3 of 32 | 0 of 31 |
| "Yarım ekmek arası köfte" read as a whole sandwich | parser, single case | 127.5 g / 289 kcal | 255 g / 579 kcal |
| | corpus of 20,216 meal texts | | 54 texts changed, all of this pattern |
| Generic names matched through the record's own terms | 428 foods in 191 meals | 67.5 % of items database-verified | 80.8 % |

### 6.2 The agent, end to end

*Table 8. The live-model suite on the live code, 2 runs. Nemotron 3.5 Super VL on the free tier; the harness lifts the site's per-minute cap so that its own pace does not refuse steps. The 10 water-tracking steps are left out, since water tracking is switched off in production.*

| | Run 1 | Run 2 | Both |
|---|---|---|---|
| Steps | 53 | 53 | 106 |
| Fully correct | 44 | 44 | **88 (83 %)** |
| Failed at the 80 s turn deadline while the provider was slow | 8 | 6 | 14 |
| Fully correct, of the steps the model answered | 44 of 45 | 44 of 47 | **88 of 92 (96 %)** |
| False "saved" claim shown to the user | 0 | 0 | **0** |
| Model calls per step | 1.64 | 1.79 | 1.72 |

A step is fully correct when the request succeeds, the expected tools are called and no forbidden one, exactly the expected number of changes is saved, the database check after the step passes, and the reply claims no change that was not made. The four answered failures are a note the model did not forget, a profile it did not fill in, a day it did not close and a goal step left without context by an earlier timeout. The scenarios were written during development, so the suite measures known kinds of request.

### 6.3 Guardrails

*Table 9. Measured effect of the guardrails.*

| Guardrail | Condition | Without | With |
|---|---|---|---|
| Claim checks (guardrail 2) | live suite | 3 of 28 steps in an earlier suite showed a false action claim (raw logs not kept) | 0 of 252 steps (4 runs of 63); 12 raw claims intercepted |
| Number verification (guardrail 3) | replies containing numbers | naive matching altered 12 of 38 correct replies; the model itself was wrong in 1 | list-aware matching altered 0 of 17 |
| Value check (guardrail 1) | live suite, weaker model | the model filled in a missing weight from context | write refused, nothing saved |
| All guards | 63 labelled cases, written alongside the guards | | 63 caught, 0 false alarms |
| Undo instead of confirmation | live suite | 9 of 63 requests ended as a pending card rather than a change | executed directly, each reversible |

The claim figures come from the same word-based detector as the check itself, and the labelled cases describe known failures, so both show coverage of known patterns rather than general accuracy. The naive number matcher's 12 alterations came from carrying a number across list items ("protein 104 g, karbonhidrat 161 g" read as protein 161 g); they are kept as regression cases.

### 6.4 Photo analysis

The photo pipeline was measured on 245 openly licensed photographs of Turkish plates from Wikimedia Commons, each run twice (490 runs per condition), with Nemotron 3.5 Super VL in every condition. A dish label and a reference calorie value were written by hand for each plate before its first run; the references are uncertain by about ±20–25 %. The final version (`v16`) has been in production since 9 December 2026.

*Table 10. Cumulative ladder: the first version rebuilt into the final one, one change per step. Differences in percentage points against the previous step, paired by plate, with 95 % bootstrap intervals. The ladder was written down before any of its results were seen; a repeat of the final version on another day moved both metrics by about 1 point.*

| Step | Change added | Mean calorie error | Dish named |
|---|---|---|---|
| S0 | First version (October 2026) | 36.3 % | 48.8 % |
| S1 | Current matching pipeline, a second question that names a repetition loop, clean-up rules | −3.3 [−8.7, +1.8] | −1.9 [−5.0, +1.2] |
| S2 | Prompt rewrite for portions and household measures (`v8`) | −0.5 [−4.6, +3.7] | +1.7 [−2.4, +5.7] |
| S3 | Appearance cues from a taxonomy of failures on development plates | +0.4 [−3.7, +4.5] | **+7.5 [+1.7, +13.2]** |
| S4 | Rice the model itself rates at confidence ≤ 0.5 is dropped | **−4.5 [−7.4, −2.1]** | 0.0 |
| S5 | The prompt's own sentence about rice (`v16`) | +1.4 [−1.3, +4.2] | +0.5 [−1.9, +3.3] |
| | **S0 → S5** | **−6.6 [−11.6, −1.8]** | **+7.8 [+1.9, +13.7]** |

- **Three changes carry the gains.** The appearance cues (S3) name more dishes but add rice to stews out of habit; the confidence filter (S4) removes it, and on 30 stew plates collected after the final version was frozen it lowers the mean calorie error by 15.1 points [−29.0, −3.5] against the previous prompt. Naming the loop in the second question (part of S1) keeps 6.9–8.4 % of runs from ending as "photo unreadable"; the previous production version (`v8`) re-asked without naming it and failed on 5.3 % of runs, the final one on 0.6 %.
- **Database grounding is provenance, not accuracy.** Removing it from the final version changes the calorie error by −1.3 points [−4.0, +1.1], but with it 86.6 % of the draft's calories trace to a database record rather than to a model estimate.
- **The model alone is a strong baseline.** Against the model with a 29-word prompt and no post-processing, the final version lowers the mean calorie error by 8.8 points [−16.0, −2.1], but does not name dishes measurably more often (+3.3 [−2.4, +9.2]), and the same 53.3 % of runs land within ±25 % of the reference. The engineering removed failure modes (loops, invented side dishes, rows that cannot be checked) more than it raised typical accuracy.
- **Cues are written as "looks like → is".** A prompt that said "X is not karnıyarık" made the model write karnıyarık on 10 plates; a unit test now rejects negative dish cues.

## 7. The agent in use

### 7.1 Anatomy

*Table 11. The agent package as published in [agent/](agent).*

| Part | Size |
|---|---|
| Code | 12,700 lines of Python in 41 modules; the largest are the tools (2,100 lines), the verifier (1,170) and the provider client (960) |
| Prompts | 70 versioned files, all kept so a logged answer can be traced to its prompt; the current tool guide is 17,600 characters, the system prompt 2,400 and the persona 5,500 |
| Tools | 28 enabled for the model |
| Cost of a message | About 12,500 input tokens per model call and 1.8 calls per message |
| Offline tests | 458 tests in 29 files, with a mocked provider |

### 7.2 What users ask

*Table 12. Coach messages in production, 13 October – 23 November 2026: 59 distinct sends from 4 accounts, most of them the developer's.*

| Kind | Sends |
|---|---|
| Tasks and questions about the user's records | 32 |
| Renaming the coach | 12 |
| Voice or keyboard tests, unreadable text | 8 |
| Greetings | 7 |
| Prompt injection or advice outside nutrition | 0 |

Successful task turns took a median of 5.5 s, other turns 3–4 s. The sample is small and comes from people who know the app; it describes early use, not a population.

### 7.3 Tuning from the request log

The request log of 13–19 October (54 coach turns) showed where the agent lost time and failed. Of 7 distinct sends that failed, 3 were refused by the site's own per-minute cap, which counted every provider call rather than every message, and 4 by provider congestion. The tool guide had grown from 6,100 to 21,400 characters with rules repeated across sections, streamed rounds recorded no token usage, and the coach-rename check read only the latest message, so "adın Asena olsun demiştim" (I told you your name is Asena) was refused.

The changes: token usage, cache hits and tool timings are recorded for every round; a message that is only a meal photo is logged without a coach round; the rename check reads the user's whole turn; repeated rules were removed from the tool guide.

*Table 13. The live-model suite (63 steps, Nemotron 3.5 Super VL) before and after these changes.*

| | Before | After |
|---|---|---|
| Fully correct steps | 37 of 63 | **44 of 63** |
| Model calls per step | 2.07 | **1.73** |
| Input tokens per call | 18,400 | **16,400** |
| Latency, p90 | 42.5 s | **32.6 s** |

A later release lets a write tool carry the reply text in a `say` field, so a turn with a single change can end after one model round; the site-wide caps were switched off once the provider's own limit proved to be the binding one (Section 8).

### 7.4 Designs rejected by measurement

*Table 14. Additions that were proposed, measured and not built.*

| Proposal | Measurement | Decision |
|---|---|---|
| A classifier model in front of the coach that filters requests before the expert model | 0 injection attempts in 59 sends (Table 12). An ideal 0.4 s gate saves about 5 % of mean latency, adds 35–40 % more provider calls, and would likely flag the 12 rename requests as manipulation | Not built; the guardrails stay after the model (Section 4) |
| A list of 10–20 likely catalog dishes sent with each photo | 119 plates. A list that contains the true dish: +13.4 points dish named [+5.9, +21.8]; a list without it: −31.9. A realistic retriever found the true dish in its top 15 for 61 % of plates; the gain breaks even at 70 % | Not built; the bottleneck is recognising the dish, not naming it |
| Two alternative dish names from the model, offered as one-tap corrections | Top-3 dish accuracy 69.6 % [58.1, 74.8] against an 80 % target; the alternatives fixed 27 % of misread runs and were mostly stock pairs | Not built |

## 8. Deployment

**Capacity.** Each account has one AI request running at a time. Site-wide per-minute, per-hour and concurrency caps are built in and switched off in production, where the provider's own rate limit is the binding one. Each job has one deadline covering retries (2, 4 and 8 s back-off), repairs and fallbacks: 180 s for a background job, 80 s for a coach turn. A photo job that still fails after the fallback model is queued again, up to 3 times; meal text falls back to the parser when the provider is busy and the parser can read every part. An optional route sends each task through Vercel AI Gateway first, with NVIDIA as the fallback; it is skipped below a minimum credit balance and ships switched off.

**Cost.** Model use costs nothing: every model is served through NVIDIA's API on its free developer tier. Other models on the same tier were tested as well; several of them queued requests for minutes at busy times, so the two in use were chosen as the fastest and most available, which keeps "model busy" errors to a minimum.

**Privacy and security.** Visitors to the sample notebook can use the AI on a temporary account that is deleted when they sign out or after a day; they are held to the same one-request-at-a-time rule. AI request logs are readable only by the owner and deleted after 90 days, or at once when the user clears the chat. Uploaded photos are re-encoded and stripped of EXIF data.

**Delivery.** About 26,000 lines of Python and 24,000 of React, with 1,468 backend tests and 606 passing Playwright browser tests. Releases are built from a copy of the live source verified by SHA-256 checksums, after a database and media backup; a failed deploy rolls back automatically, database included, and the release script runs the full backend suite against a throwaway PostgreSQL database first. The app runs on a self-hosted server with Docker Compose behind Caddy, with two worker containers; backups are taken daily and a copy is kept on a second machine. Development used AI coding agents (Claude Code and Codex) on parallel branches, each in its own worktree with its own test server.

## 9. Limitations

- **Small samples.** The production figures come from 4 accounts; the evaluation uses synthetic users, and the live-model suite's scenarios were written during development, so it measures known kinds of request.
- **Approximate references.** Reference calories for meal texts and photos are set by hand from typical composition values; differences of a few points are within their uncertainty, and only the larger paired effects should be read as real.
- **Word-based checks.** Several guardrails match words, so phrasing they do not cover can pass; the prompt-injection boundaries have not been tested with adversarial inputs.
- **One provider on a free tier.** All results are for NVIDIA-hosted Nemotron models; latency varies from day to day and is not compared across days.
