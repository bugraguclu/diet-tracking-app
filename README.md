<div align="center">

# Diet Tracking App

**Your diet’s best friend.**

A nutrition tracker built for Turkish food, with an agentic AI coach that does the work for you.

[![Live app](https://img.shields.io/website?url=https%3A%2F%2Fyemek-takibi.duckdns.org&label=live%20app&up_message=online&down_message=offline)](https://yemek-takibi.duckdns.org)
[![Platform: web, iOS, Android](https://img.shields.io/badge/platform-web%20%C2%B7%20iOS%20%C2%B7%20Android-lightgrey?logo=pwa)](#try-it)
[![AI agent: NVIDIA Nemotron](https://img.shields.io/badge/AI%20agent-NVIDIA%20Nemotron-76B900?logo=nvidia&logoColor=white)](TECHNICAL.md)
[![Django 5.2](https://img.shields.io/badge/Django-5.2-092E20?logo=django&logoColor=white)](#built-with)
[![React 19](https://img.shields.io/badge/React-19-149ECA?logo=react&logoColor=white)](#built-with)
[![Agent source: MIT](https://img.shields.io/badge/agent%20source-MIT-blue)](agent)

[Try it](#try-it) · [Screenshots](#screenshots) · [Agentic AI coach](#agentic-ai-coach) · [Features](#key-features) · [Technical report](TECHNICAL.md) · [Photo study](PHOTO_EVALUATION.md) · [Agent source](agent)

</div>

Diet Tracking App turns a sentence like "2 yumurta, 1 dilim beyaz peynir" or a photo of your plate into calories and nutrients, using a food database built around Turkish cooking. An AI coach keeps your meals, goal and daily targets up to date when you ask, and sends summaries and alerts on a schedule you set. It is for anyone who wants to lose or gain weight, eat better, or simply know what is on their plate, without weighing every gram.

## Try it

Open **[yemek-takibi.duckdns.org](https://yemek-takibi.duckdns.org)** in any browser. It opens a sample notebook with the AI coach switched on, so you can try everything without signing up; what you change stays private to your visit. To keep your own records, open an account with an email address or Google.

## Screenshots

<table align="center">
  <tr>
    <td align="center" width="33%"><img src="assets/screens/today.png" alt="The Today screen: 613 kcal left of a 1,660 kcal target, protein, carbohydrates, fat and fiber against their targets, and the day's meals"></td>
    <td align="center" width="33%"><img src="assets/screens/add.png" alt="Adding a meal by typing: one sentence read into boiled eggs, white cheese, olives, a köfte sandwich and tea, each with its household measure, 865 kcal in total"></td>
    <td align="center" width="33%"><img src="assets/screens/nutrition.png" alt="Nutrition averages for the last month: 1,860 kcal, 89 g protein and 22 g fiber against their targets"></td>
  </tr>
  <tr>
    <td align="center"><sub><b>Today</b><br>where the day stands</sub></td>
    <td align="center"><sub><b>Add a meal</b><br>in your own words</sub></td>
    <td align="center"><sub><b>Nutrition</b><br>averages against your targets</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="assets/screens/coach.png" alt="The coach logging two boiled eggs for breakfast and noting a peanut allergy from one message, each change with an undo button"></td>
    <td align="center"><img src="assets/screens/edit.png" alt="The coach changing a logged breakfast from 2 eggs to 3 and updating it from 155 to 232 kcal, with an undo button"></td>
    <td align="center"><img src="assets/screens/tasks.png" alt="The Tasks panel: a weekly summary every Monday at 09:00, and an alert when calories go 20 % over the target"></td>
  </tr>
  <tr>
    <td align="center"><sub><b>Coach</b><br>two requests, one message</sub></td>
    <td align="center"><sub><b>Edits</b><br>made when you ask, undone in a tap</sub></td>
    <td align="center"><sub><b>Tasks</b><br>the coach checks in on its own</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="assets/screens/progress.png" alt="The weight chart with the 64 kg goal line, a BMI of 24.1 and a waist-to-height ratio of 0.48"></td>
    <td align="center"><img src="assets/screens/goal.png" alt="Setting a goal: from 67.2 to 62 kg by 20 April 2027, at 0.2 kg a week over 26 weeks"></td>
    <td align="center"><img src="assets/screens/dial.png" alt="The dial gallery with the butterfly dial chosen for the Today card"></td>
  </tr>
  <tr>
    <td align="center"><sub><b>Progress</b><br>weight against the goal</sub></td>
    <td align="center"><sub><b>Goals</b><br>a plan with an arrival date</sub></td>
    <td align="center"><sub><b>Dials</b><br>a Today card of your own</sub></td>
  </tr>
</table>

<p align="center"><sub>The screenshots use a sample account.</sub></p>

## Why Diet Tracking App

|                     | |
|:--------------------| :-- |
| **Turkish**         | 477 foods centred on Turkish cooking, 134 of them calculated from their recipes: from mercimek çorbası and karnıyarık to regional dishes such as keşkek, kuymak and perde pilavı. Amounts are understood in 22 household measures, from a tea glass to a matchbox-sized piece of cheese. |
| **Agentic**         | The coach does what you ask instead of telling you where to tap, with the same checks as the app's own forms. See [what it can do](#agentic-ai-coach). |
| **Engineered**      | The AI reads your words; the calories come from the food database. On 40 Turkish meal descriptions kept out of development, this cut the typical calorie error from 13 % with the AI alone to 5 %. |
| **Measured**        | AI changes are measured, including on data kept apart from development. A study on 245 real photos of Turkish plates rebuilt the photo reader one change at a time and found which three changes carry its gains. See the [photo study](PHOTO_EVALUATION.md). |
| **Proactive**       | Weekly summaries, morning plans and target alerts arrive without being asked for, on a schedule you set. |
| **In your control** | Every change the coach makes comes with an undo button, and a meal it deletes can be restored for 10 minutes. A check stops the coach from saving an age, a weight or a food that does not appear in your own messages, and everything it remembers about you is listed and can be deleted. |
| **Private**         | The app does not send your name or email address to an AI model. Download everything as an Excel report or a complete JSON copy, and erase it all from Settings. |

## Agentic AI coach

The coach is an AI agent, not a chatbot. It reads your records and changes them with the app's own tools, and it answers questions about them. Write to it in everyday Turkish, by typing or by voice, and ask for several things in one message. Each change appears as a card with an undo button. Its source code is open: [agent/](agent).

**Meals**
- **Logs a meal from a sentence or a photo.** "Kahvaltıda 2 haşlanmış yumurta ve 1 dilim beyaz peynir yedim" becomes a meal in your own measures, with values from the food database for every food it matches. If you leave out an amount, the coach can use what you usually eat.
- **Corrects a meal.** It can change an amount, add or remove a food, or move the meal to another time, day or meal slot: "kahvaltıdaki yumurta 2 değil 3 taneydi".
- **Repeats and saves meals.** "Dünkü öğle yemeğinin aynısı" and "her zamanki kahvaltım" work, and any meal can be saved so it can be added again in one tap.
- **Plans ahead.** A meal for a future day is saved as a plan, and marked as eaten when you say so.
- **Deletes a meal only when you say so,** with words such as "sil" (delete) or "yemedim" (I didn't eat it).

**Body, goals and targets**
- **Fills in your profile from one sentence.** "32 yaşında erkeğim, 178 cm, 84 kiloyum, masa başı çalışıyorum, haftada 2 gün spor yapıyorum" sets your age, sex, height, weight, activity level and training days.
- **Records measurements.** Weight, body fat, muscle mass, and waist, hip, chest, arm and thigh circumference, with a note in your own words ("sabah aç karnına").
- **Suggests and sets a goal.** It proposes a healthy target and weekly pace from your BMI, sets a goal by a date or a pace, and works out the new daily calories and macros.
- **Manages several goals.** It adds, edits or deletes personal goals such as "yaza kadar karın kası yapmak", and applies a goal's plan to your daily targets when you ask.
- **Adjusts daily targets,** to a new value or by a difference: "kaloriyi 200 azalt", "proteini 20 g artır".

**Answers and memory**
- **Answers from your records.** It covers today's totals and what is left, any past day, and trends in meals, measurements and goals over weeks, months or years, with links to the right page or chart: "Son iki haftam nasıl geçti?"
- **Looks up foods.** It gives values per 100 g and per household measure: "1 kase mercimek çorbası kaç kalori?"
- **Reads what you attach,** such as a meal photo to log or a diet plan as a PDF, Word, text or CSV file.
- **Remembers you.** It notes lasting facts you tell it, such as allergies, foods you avoid, injuries, training and meal routines or a plan you follow, and forgets one when it no longer applies. After each message, a background check looks for lasting facts you mentioned in passing; any it saves appears with an undo button. Every note is listed, and you can edit or delete it.
- **Recalls past conversations,** by date or by a word: "geçen hafta protein tozundan konuşmuştuk". You can also search conversations yourself and pin the replies you want to keep.
- **Goes by the name you give it.** "Bundan sonra adın Defne olsun" renames the coach everywhere in the app.

**Working on its own**
- **Runs scheduled tasks.** Every day, week or month at a time you choose, it does the task and writes the result to the chat: a weekly summary every Monday at 09:00, a morning meal plan, a monthly weight report.
- **Sends target alerts.** Today's totals are checked every minute, and a short message with one suggestion arrives when calories, protein, carbohydrates, fat or fiber go a set percentage over or under the target, at most once a day per alert.
- **Is set up in plain words.** "Her pazartesi 9'da haftalık özetimi gönder" or "protein hedefimin %20 altında kalırsam akşam 8'de haber ver" creates a task; the Tasks panel has ready-made ones, and any task can be paused, edited, stopped or run right away.
- **Stays read-only.** A task only reads your records and never changes them, since you are not there to undo it. A run that is hours late is skipped rather than sent, so a morning plan never arrives in the evening.

## Key features

| Feature | |
| :-- | :-- |
| **Type a meal** | Write it the way you would say it. Every line shows its calories before you save. |
| **Photograph a meal** | The AI names the foods and portions on the plate; the food database supplies the values for the foods it matches. |
| **Scan a barcode** | Packaged products, with label values from Open Food Facts. |
| **Nutrition** | Calories, protein, carbohydrates, fat and fiber against your daily targets. |
| **Journal and calendar** | Search past meals, and see each day coloured by how it went against the target. |
| **Progress** | Weight against your goal, BMI, waist-to-height ratio and body composition. |
| **Reuse meals** | Save a meal, copy it to another day, or plan tomorrow's meals ahead. |

## Make it yours

|  | |
| :-- | :-- |
| **Goals** | Lose, keep or gain weight, build muscle, or aim for a waist or body-fat target, with several goals side by side. You see the arrival date and the new daily targets before you save. |
| **Targets** | Daily calories and macros are calculated from your age, sex, height, weight, activity level and strength training, or set by hand and reset with one tap. |
| **Health and diet** | The coach knows your allergies, lactose sensitivity and gluten-free eating. A suggestion that names a recorded allergen, such as nuts, eggs or milk, or a food with gluten is replaced with a short explanation. |
| **Today screen** | Move, hide and bring back its cards; on desktop, widen or resize the chart. |
| **Today card** | 25 dial designs: animated scenes that follow the time of day or the season, quiet patterns, or your own photo, which stays on your device. The whole app takes on the dial's colours. |

<p align="center">
  <img src="assets/desktop-today.png" alt="The Today screen on desktop: sidebar, energy left, macros, meals, and the coach box with calorie and weight trends">
  <br>
  <sub>The same notebook on desktop.</sub>
</p>

## Built with

| Layer | Technology |
|---|---|
| AI | An LLM agent with tool calling on NVIDIA NIM: Nemotron 3.5 Super VL for the coach, meal text and meal photos, Nemotron 3 Nano Omni as the photo fallback |
| Backend | Python 3.13, Django 5.2, PostgreSQL 17 and two background workers for photos, memory and the coach's tasks |
| Frontend | React 19 and Vite, installable as a progressive web app |
| Infrastructure | Docker Compose on a self-hosted server behind Caddy, with daily backups kept on a second machine |
| Quality | 1,468 backend tests, 606 passing browser tests (Playwright) and a live-model evaluation suite for the agent, and a benchmark of 245 real photos of Turkish plates |

How the agent is designed, kept safe, measured and used is in the **[technical report](TECHNICAL.md)**; how the photo reader was measured is in the **[photo study](PHOTO_EVALUATION.md)**; the agent's code is in **[agent/](agent)**.

> [!NOTE]
> Diet Tracking App is not a medical application. Its numbers are estimates; for a health condition, pregnancy or an eating disorder, follow a professional's advice.

## About

Built by **Buğra Güçlü**, an Industrial Engineering and Business Administration student at Galatasaray University working on applied AI. I designed the product and its AI agent, defined how it is evaluated and decided what ships; much of the code was written with AI coding agents (Claude Code and Codex) under that direction.

The coach agent is open source under the MIT License in [agent/](agent); the rest of the app's code is private, and I'm happy to walk through it. [LinkedIn](https://www.linkedin.com/in/bugraguclu) · [GitHub](https://github.com/bugraguclu)
