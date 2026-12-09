# Estimating Turkish meals from a single photo: an ablation over prompt, grounding and post-processing

**Diet Tracking App photo study** · Buğra Güçlü · December 2026

The app is described in [README.md](README.md) and its coach agent in the [technical report](TECHNICAL.md). The final version measured here (`v16`) has been in production since 9 December 2026. "Live" in the tables is the version that was in production during the study (`v8`).

[Abstract](#abstract) · [1. System](#1-system) · [2. Setup](#2-evaluation-setup) · [3. Results](#3-results) · [4. Cumulative ladder](#4-what-each-change-added-a-cumulative-ladder) · [5. Limitations](#5-limitations) · [6. Reproduction](#6-reproduction)

## Abstract

We evaluate the photo-to-meal path of a Turkish nutrition tracker on 245 real, openly licensed photographs of Turkish plates. The vision-language model is the same in every condition: `nvidia/nemotron-3.5-super-vl-120b-a12b` on the NVIDIA free tier. We compare five systems, each run twice per plate (490 runs per system):

- the model alone, with a 29-word prompt;
- the first shipped version (2026-10-13);
- the live version (`meal_photo.v8`);
- an error-driven revision (`v15`);
- the final version (`v16`).

For every system we also record the model's first raw answer, which separates what the prompt contributes from what database grounding and code contribute.

Compared with the live version, the final version:

- names the dish correctly on 10.8 percentage points more plates (95 % CI +4.7 to +16.7);
- removes unreadable-photo failures (5.3 % → 0.6 %);
- raises the share of calories backed by the food database from 69.8 % to 86.6 %.

On the 30-plate test set, collected after v16 was frozen, the final version lowers the mean absolute calorie error by 15.1 points relative to v15 (CI −29.0 to −3.5).

A cumulative ladder rebuilds v16 from the first version one change at a time (§4). Three changes carry measurable gains: error-taxonomy appearance cues (dish named +7.5, CI +1.7 to +13.2), a confidence filter for habitually added rice (calorie error −4.5, CI −7.4 to −2.1; −15.1 on the test set), and a loop-aware second question (prevents 6.9–8.4 % of runs from failing). Swapping in the current matching pipeline, the October prompt rewrite and the prompt's own rice cue do not move calorie error or dish naming measurably.

Against the model alone with the short prompt, the gains are smaller:

- mean absolute calorie error is 8.8 points lower (CI −16.0 to −2.1);
- dish naming does not change measurably (+3.3, CI −2.4 to +9.2);
- the share of runs within ±25 % of the reference calories is the same (53.3 %).

Most of the engineering effort therefore went into removing failure modes, not into raising typical accuracy. Those failure modes are repetition loops, invented side dishes, and food database rows that cannot be checked.

## 1. System

A photo is sent to the vision model with a versioned Turkish instruction prompt (`meal_photo.vNN.md`; every shipped version, `v16` included, is in [agent/assist/prompts](agent/assist/prompts)). The model returns JSON: one row per food, with name, grams, a household measure, nutrients and a 0–1 confidence.

The application then turns that answer into a draft ([`tasks.photo_draft`](agent/assist/tasks.py) → `tasks.meal_draft` → [`verify.verify_foods`](agent/assist/verify.py)):

1. **Schema and loop checks.** A malformed or looping answer is asked again once. Since v11, the second question names the problem.
2. **Clean-up rules.** Placeholder rows are dropped; a white drink beside a savory main becomes ayran. Since v16, rice the model itself is unsure of is removed (§4.3).
3. **Database grounding.** Each row is matched against the local food database. A matched row receives database values (`ai_checked` / `database`); an unmatched row keeps the model's estimate.

The user sees and edits the draft before anything is logged.

## 2. Evaluation setup

### 2.1 Data

The 245 photographs come from Wikimedia Commons. No synthetic images are used. Licenses:

| License | Photos |
|---|---|
| CC BY-SA 4.0 | 177 |
| CC BY-SA 3.0 | 23 |
| CC0 | 17 |
| CC BY 2.0 | 8 |
| CC BY-SA 2.0 | 8 |
| CC BY 3.0 | 5 |
| CC BY 4.0 | 4 |
| Public domain | 3 |

The photos cover street food, kebabs, breakfasts, home stews, mezes and desserts. One image shows no food.

Truth for each plate was written by hand before the plate was first run:

- the visible components, as regular expressions;
- a dish label, where the plate has a named dish (212 plates);
- a reference calorie value (225 plates; median 430 kcal, range 72–1160): catalogue portion values multiplied by estimated grams.

The reference calories are rough. We treat them as ±20–25 % uncertain.

| Split | Plates | Use |
|---|---|---|
| Development | 127 | Error analysis and prompt/code changes |
| Validation | 88 | Never used to choose wording. Two observations from it motivated changes: the gözleme/sucuk cues in v12, and the invented rice that led to v16 |
| Test | 30 | Stews, vegetable dishes and casseroles served alone (24) or with rice (6). Photos and truth collected after v16 was frozen; not looked at during development |

### 2.2 Conditions

| ID | Prompt | Post-processing and grounding | Notes |
|---|---|---|---|
| **Model alone** | 29-word task statement (`v0`) | none: the model's first schema-valid answer | baseline |
| Short prompt + pipeline | `v0` | current pipeline (v15 code) | isolates the pipeline |
| **First version** | `v1` (444 words) | code at 2026-10-13 (`dcb283c7`) | the model's reasoning mode disabled (see §5) |
| **Live** | `v8` (652 words) | code of release 2026-11-25 | in production until 2026-12-09 |
| **v15** | `v15` (1,275 words) | v15 code | error-driven revision |
| **v16** | `v16` (1,300 words) | v15 code + rice-confidence filter | final; in production since 2026-12-09 |
| Ladder S1 | `v1` | current code (v16 pipeline, rice filter off by replay) | §4 |
| Ladder S2 | `v8` | current code (rice filter off by replay) | §4 |

Every condition was run twice per plate, with at most two parallel processes. For five of the seven sets, the live and v15 runs are from the previous day, with the same model and images. Runs that failed on provider congestion (HTTP 429/503 or the 45 s deadline) were repeated. Two such runs remained and are excluded, both from the model-alone baseline. A runner bug recorded runs that stayed congested through all eight retries as empty meals instead of as congestion; this hit 66 first-version runs and one v16 run. They were rerun on 2026-12-08, and all tables here use the corrected data. The first version had appeared 7.8 points worse in calorie error and 6.8 points worse in dish naming than it is.

### 2.3 Metrics

All metrics are averaged over the two runs of a plate first, then over plates.

| Metric | Definition |
|---|---|
| Calorie error | \|draft kcal / reference − 1\|, capped at 300 %. A run that ends as "photo unreadable" counts as 100 %. |
| Within ±25 % | Share of runs with calorie error ≤ 25 %. |
| Dish named | Some row's name matches the plate's dish label. |
| Visible found | Share of the plate's visible components that appear among the rows. |
| Invented rows | Rows matching nothing on the plate. Cooking fat, sauces and spices are not counted. |
| Failure | Share of runs that end as "photo unreadable". |
| DB-backed kcal | Share of draft calories whose row was matched to the food database. |

Differences between conditions are paired by plate. We report them with 95 % percentile bootstrap intervals over plates (4,000 resamples, seed 7).

## 3. Results

### 3.1 Ladder over all plates (245 plates, 2 runs each)

| | Model alone | First version | Live (v8) | v15 | **v16** |
|---|---|---|---|---|---|
| Failure % | 0.4 | 0.6 | 5.3 | 0.6 | 0.6 |
| Calorie error, mean (median) % | 38.1 (24.6) | 36.3 (26.2) | 31.9 (21.8) | 32.5 (24.5) | **29.3** (23.3) |
| Within ±25 % | 53.3 | 51.3 | 56.6 | 54.9 | 53.3 |
| Dish named % | 53.3 | 48.8 | 45.8 | 56.1 | **56.6** |
| Visible found % | 77.8 | 77.9 | 73.8 | 78.5 | 76.9 |
| Invented rows / run | 0.5 | 0.5 | 0.5 | 0.4 | 0.4 |
| DB-backed kcal % | 0 | 82.4 | 69.8 | 86.4 | **86.6** |
| Latency, mean (median) s | 10.4 (8.2) | 6.6 (5.7) | 9.1 (5.7) | 9.0 (7.5) | 8.0 (6.0) |

Latency depends on free-tier load on the day of the run and is not a controlled comparison.

### 3.2 Paired steps (all plates)

| Step | Calorie error | Dish named | Visible found | Failure |
|---|---|---|---|---|
| Model alone → first version | −2.1 [−9.5, +5.1] | −4.5 [−8.7, −0.2] | +0.2 [−2.8, +3.3] | +0.2 [0.0, +0.6] |
| First version → live | −4.9 [−9.8, −0.1] | −3.1 [−7.8, +1.7] | −4.0 [−7.7, −0.4] | +4.7 [+2.4, +7.3] |
| Live → v15 | +1.4 [−2.6, +5.6] | **+10.4 [+4.2, +16.5]** | +4.5 [+0.4, +8.4] | **−4.7 [−7.3, −2.4]** |
| v15 → v16 | −3.2 [−7.3, +0.8] | +0.5 [−2.1, +3.1] | −1.6 [−3.6, +0.5] | 0.0 |
| Live → v16 | −1.7 [−5.0, +1.8] | **+10.8 [+4.7, +16.7]** | +3.1 [−1.1, +7.2] | **−4.7 [−7.3, −2.4]** |
| Model alone → v16 | **−8.8 [−16.0, −2.1]** | +3.3 [−2.4, +9.2] | −0.9 [−5.4, +3.7] | +0.2 [0.0, +0.6] |

### 3.3 Plates never used for tuning (validation + test, 118 plates)

| | Model alone | First version | Live | v15 | **v16** |
|---|---|---|---|---|---|
| Calorie error, mean (median) % | 34.5 (25.4) | 37.2 (26.4) | 31.7 (22.6) | 37.3 (25.7) | **27.8 (21.0)** |
| Within ±25 % | 52.2 | 50.9 | 53.9 | 52.2 | **57.0** |
| Dish named % | 45.6 | 44.2 | 39.3 | 48.1 | **48.5** |
| Visible found % | 70.0 | 71.3 | 64.1 | 69.7 | 68.8 |
| Failure % | 0 | 0 | 2.5 | 0 | 0 |
| DB-backed kcal % | 0 | 79.4 | 66.2 | 80.6 | **81.1** |

Paired: live → v16 gives dish +9.2 [+1.5, +17.5] and calorie error −3.9 [−8.8, +0.8]. v15 → v16 gives calorie error −9.5 [−16.1, −3.6].

### 3.4 Test set (30 stew plates, collected after v16 was frozen)

| | Model alone | First version | Live | v15 | **v16** |
|---|---|---|---|---|---|
| Calorie error, mean (median) % | 34.7 (23.2) | 32.9 (26.8) | 29.4 (24.0) | 36.7 (21.6) | **21.7 (11.8)** |
| Dish named % | 53.3 | 53.3 | 36.7 | 43.3 | 41.7 |
| Rice invented on a rice-free plate (runs) | 5/48 | 5/48 | 4/48 | 12/48 | **3/48** |
| Rice found where served | 12/12 | 12/12 | 12/12 | 12/12 | 12/12 |

Paired calorie error: v15 → v16 −15.1 [−29.0, −3.5]; live → v16 −7.8 [−15.2, −0.6].

On this set the revised prompts name the dish less often than the model alone or the first version (41.7 vs 53.3 %). Most of its dishes (pırasa, bamya, tas kebabı, nohut) have no appearance cue in the prompt; the cause was not isolated.

## 4. What each change added: a cumulative ladder

### 4.1 Design

The ladder starts from the first version and adds one change per step, ending at v16. Every step is compared with the previous one on the same 245 plates, paired by plate.

| Step | Configuration | How it was obtained |
|---|---|---|
| S0 | First version: `v1` prompt, code of 2026-10-13 | Runs of §3 |
| S1 | + current pipeline: database matching with name normalisation, loop-aware second question, clean-up rules. Prompt still `v1`, rice filter off | New runs (2026-12-07/08) |
| S2 | + October prompt rewrite (`v8`): portions, household measures, one-person share | New runs (2026-12-07/08) |
| S3 | + error-taxonomy appearance cues (`v15`) | Logged v15 answers replayed through current code, rice filter off |
| S4 | + confidence filter for habitual rice | Same answers as S3, filter on: an exact pair |
| S5 | + the prompt's own rice cue (`v16`) | Logged v16 answers replayed through current code |

The S1 and S2 replays turn the rice filter off, so that the filter enters the ladder only at S4. Replaying the logged v16 answers through current code reproduces the logged v16 results exactly, so replay itself adds no error.

**Noise floor.** v16 was run again on 2026-12-07. Against its 2026-12-05 runs, the differences are −1.0 points of calorie error [−3.5, +1.3] and −1.2 points of dish naming [−3.3, +0.9]. We call a step *large* when its effect is at least 4 points and its 95 % CI excludes zero.

The ladder was written down before any of its results were seen. A leave-one-out design was declared first and then replaced unseen.

### 4.2 Results (all 245 plates)

| Step | Calorie error | Dish named | Failure | Within ±25 % |
|---|---|---|---|---|
| S0 first version (level) | 36.3 % | 48.8 % | 0.6 % | 51.3 % |
| S1 + current pipeline | −3.3 [−8.7, +1.8] | −1.9 [−5.0, +1.2] | −0.2 [−0.6, 0.0] | +3.5 [−3.3, +10.4] |
| S2 + October prompt rewrite | −0.5 [−4.6, +3.7] | +1.7 [−2.4, +5.7] | +0.2 [0.0, +0.6] | −3.8 [−9.5, +2.0] |
| S3 + error-taxonomy cues | +0.4 [−3.7, +4.5] | **+7.5 [+1.7, +13.2]** | 0.0 | +3.5 [−2.7, +9.7] |
| S4 + rice confidence filter | **−4.5 [−7.4, −2.1]** | 0.0 | 0.0 | +2.9 [+1.1, +5.1] |
| S5 + prompt rice cue = v16 | +1.4 [−1.3, +4.2] | +0.5 [−1.9, +3.3] | 0.0 | −4.4 [−9.1, +0.2] |
| **S0 → S5 total** | **−6.6 [−11.6, −1.8]** | **+7.8 [+1.9, +13.7]** | 0.0 | +1.8 [−4.6, +8.2] |

On held-out plates (validation + test, 118), the total is −9.4 points of calorie error [−17.0, −2.6] and +4.4 of dish naming [−4.4, +13.1]. On the 30-plate test set, the total is −11.2 points of calorie error [−21.2, −1.1] and +25.0 points within ±25 % [+6.7, +43.3].

### 4.3 What made a large difference

- **Error-taxonomy appearance cues (S3).** Failures on development plates were sorted by kind: wrong dish, a dish split into its parts, an invented side, a loop. Each kind got a positive appearance cue, such as "sliced on a board → one pide, 1 adet".
  - Dish named: +7.5 points [+1.7, +13.2]. Held-out plates: +8.3 [−0.5, +17.0].
  - Visible components found: +5.0 [+0.5, +9.2]. DB-backed kcal: +13.3 [+10.0, +16.8].
  - Side effect: on held-out plates, calorie error rose by 6.3 points [+0.2, +12.9]. The cause was rice the model added to stews out of habit, which S4 removes.
- **Confidence filter for habitual rice (S4).** A rice or pilaf row is dropped when the model's own confidence is at most 0.5. On development plates, 72 of 94 invented rice rows sat at that level, against 13 of 356 real ones.
  - Calorie error: −4.5 [−7.4, −2.1] on all plates, −7.9 [−13.3, −3.3] held-out, −15.1 [−29.3, −4.1] on the test set.
  - Within ±25 %: +2.9 on all plates, +5.2 held-out, +13.3 on the test set.
  - Cost: real rice found fell from 70 to 68 of 78 runs. One example is a bulgur side the model named "Pilav" at low confidence.
- **Loop-aware second question (part of S1).** When an answer repeats one row until the list is full, the second request says so ("you wrote the same food row by row; write each food once"). Without it, the current pipeline would report the photo as unreadable. This was measured as an exact offline pair, scoring those runs as failures:
  - with the `v1` prompt, 8.4 % of runs would fail [5.3, 11.6];
  - with `v8`, 6.9 % [4.3, 10.0];
  - with `v16`, 1.4 % [0.2, 2.9]. The v16 prompt itself loops less often: 12 of 490 first answers, against 41 with `v1`.

  The live release re-asked the same question without naming the loop and failed on 5.3 % of runs; v16 fails on 0.6 %.

### 4.4 What did not move accuracy measurably

- **Current matching pipeline on the first prompt (S1).**
  - Calorie error: −3.3 [−8.7, +1.8].
  - With the `v1` prompt, the share of calories backed by the database fell from 82.4 % to 49.6 %: the current matcher accepts fewer of that prompt's row names. The cause was not isolated further.
- **October prompt rewrite (S2).** Calorie error and dish naming do not change measurably. DB-backed kcal rises by 23.6 points, and visible components found fall by 3.8 [−7.5, −0.2]. The rules were written for an earlier, weaker model.
- **The prompt's rice cue (S5).** It adds nothing once the filter exists: calorie error +1.4 [−1.3, +4.2]. Without the filter it does not help either: v16 against v15 prompt, both unfiltered, gives +0.9 [−2.2, +4.1]. The filter, not the prompt sentence, removes the invented rice.
- **Database grounding.** Removing it from v16 changes calorie error by −1.3 [−4.0, +1.1]. Its value is provenance, not accuracy: 86.6 % of draft calories trace to a database record instead of a model guess.

### 4.5 Caveats

- **Steps are not additive, and order matters.** The cues raised rice inventions, and the filter then removed them. Taken together, S2 → S4 gives dish +7.5 [+1.7, +13.4] and calorie error −4.1 [−7.5, −1.1].
- **S0 → S1 also changes decoding.** The first version ran with the model's reasoning mode off (§5); S1 and later steps run with it on.
- **S3–S5 are replays.** Their model answers come from v15/v16 code. Upstream behaviour such as the second question was therefore that code's, not current code's.

### 4.6 Other methods

| Method | Effect |
|---|---|
| **Real-photo benchmark with pre-written truth** | Made the rows above measurable. It exposed failures invisible in unit tests: pide slices looping to 20 rows, carrot slices becoming 200 kcal of baklava ("Havuç dilimi" is a baklava name), invented rice. |
| **Logging every raw attempt** | Separates prompt effects from pipeline effects, and makes every offline replay above possible. |
| **Positive cues instead of negative ones** | v13 used cues such as "X is not karnıyarık". The model copied the named dishes: karnıyarık appeared on 10 plates, rice on 16, İskender on 6. v14/v15 state only "looks like → is". A unit test now forbids negative dish cues (`test_dish_cues_do_not_name_the_wrong_dish`). |
| **Paired plate bootstrap, held-out splits, declared ladder** | Caught a hidden calorie loss behind a dish gain (S3 on held-out plates) and a runner bug that had made the first version look 7.8 points worse in calorie error (§2.2). |

## 5. Limitations

- **Reference calories are estimates.** Truth kcal is catalogue values × estimated grams. A 5-point difference in mean calorie error is within the plausible noise of the reference itself. Only the larger, paired effects above should be read as real.
- **Two runs per plate.** The model is not deterministic at the provider's default sampling. Single plates swing by more than 100 points between runs, so per-plate claims are not supported.
- **First-version compatibility.** The first version's code did not strip the model's reasoning text. Under its 3,500-token budget the current model returned empty content. We disabled reasoning (`enable_thinking: false`) for that condition only, so its numbers mix version and decoding-mode effects.
- **Split contamination.** The validation sets were never used to choose wording, but they did reveal two problems that were then fixed. Only the 30-plate test set is clean, and it covers a single dish family (stews), where invented rice is the main error mode.
- **Small ±25 % gains.** On all plates, no step moves the share of runs within ±25 % of the reference by 4 points or more. The rice filter adds 2.9 [+1.1, +5.1] there, and 13.3 on the stew test set. Typical portion estimation is bounded by the model and the photo, not by the prompt.
- **One model, free tier.** Results are for one model on a rate-limited endpoint. Latency figures are not comparable across days.

## 6. Reproduction

The benchmark tooling (runner, scorer, ladder and bootstrap scripts), the hand-written truth and the list of photo sources with their licenses are kept in the private repository; the photos themselves are on Wikimedia Commons. Every model attempt is logged raw, so each replayed condition in §4 can be rebuilt from logged answers without new model calls. The behaviours above are covered by 13 unit tests on Turkish plates, and a test forbids negative dish cues in the prompt. The API key is read from the environment and never logged.
