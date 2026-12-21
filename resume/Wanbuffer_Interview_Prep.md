# Wanbuffer – Flutter Intern: First-Round Interview Prep

## What the emails say (received 17 Dec 2026, from hr@wanbuffer.in)
- Role: **Flutter Intern**, first round of recruitment.
- Format: **AI-led video interview** inside the app (recrutly.ai). Uses your **camera + microphone**. No Zoom, no in-person.
- Two emails: (1) "Select Your Interview Slot" – slot-picker link; (2) "Your Interview Link" – direct "Join Interview" link.
- **Both links say they expire in 24 hours.** They arrived ~11:15 AM IST on 17 Dec, so they may stop working around **11:15 AM IST on 18 Dec**. The slot link also carries `book_by=2026-12-20`, so the two emails disagree – don't rely on the later date.
- Questions: hr@wanbuffer.in

## Do tonight
1. Open the **Select Interview Slot** email and book a slot (if you haven't). If your slot is tomorrow morning, make sure it's before the link expiry.
2. Test camera + mic in the browser/app you'll use. Use a charged laptop (plugged in), stable Wi-Fi, phone hotspot as backup.
3. Quiet room, light in front of you (not behind), plain background, headphones if echo.
4. Open your resume and the GitHub / pub.dev pages so you can recall numbers.
5. Sleep. AI interviewers score on clarity and structure, not on cramming.

## How to answer an AI-led interview
- It scores transcripts: **speak in complete, structured sentences**, 45–90 seconds per answer.
- Use **Situation → what I did → result/number**. Name technologies explicitly (Riverpod, Drift, BLE, Shorebird) – keywords matter.
- Don't go silent to think; say "Let me think for a second" then answer. If you don't know, say what you'd try.
- Look at the camera, not the screen.

## 60-second intro (adapt)
"I'm Mann, a Flutter developer from Gandhinagar. I finished my B.E. in Computer Engineering at LDRP-ITR in 2026 and have about a year of hands-on experience from two internships. At PrintDeed I built Pixovo, a photo-book printing app with a book editor, Google Photos and Facebook import, direct S3 uploads, Authorize.Net checkout and Shorebird OTA updates. Before that, at TechyPanther, I built Flutter apps with Provider, GetX and Firebase. Outside work I've published six packages on pub.dev, each with 160/160 pub points, and built projects like an offline-first retail POS and a BLE dashboard for an electric motorcycle. I'm looking to join a team where I can keep shipping Flutter apps and learn from senior engineers."

## Your strongest stories (pick 2–3)
| Story | Hook | Numbers to quote |
|---|---|---|
| **Pixovo** (PrintDeed) | Production photo-book app: import, editor, checkout | 25+ internal Android builds, Shorebird OTA, HEIC handling, disk-cached thumbnails |
| **pub.dev packages** | Shows quality discipline | 6 packages, 160/160 each, ~200 tests, 0 analyzer warnings |
| **My Revolt RV400 app** | Hard problem: BLE + offline | Riverpod, Drift, 148 tests, GitHub Actions CI |
| **Go Retail POS** | Hardware + offline-first | ESC/POS printing, sub-5-second checkout, 56 tests |

## Likely technical questions (Flutter intern level) – short answers
**Flutter basics**
- *StatelessWidget vs StatefulWidget?* Stateless has no mutable state; Stateful holds a `State` object that survives rebuilds and calls `setState` to schedule a rebuild.
- *Widget / Element / RenderObject trees?* Widgets are immutable configs; Elements are the live instances that hold position and state; RenderObjects do layout and paint. Rebuilding widgets is cheap because Elements are reused when type + key match.
- *What are Keys for?* Preserve state when widgets move in a list (e.g. your drag-and-drop page reordering – use `ValueKey`/`ObjectKey`).
- *StatefulWidget lifecycle?* `createState → initState → didChangeDependencies → build → didUpdateWidget → dispose`.
- *`const` constructors?* Compile-time constants let Flutter skip rebuilding that subtree.
- *Hot reload vs hot restart vs full restart?* Reload keeps state and injects code; restart resets state; full restart needed for native/asset/main-init changes.

**Layout**
- *Expanded vs Flexible?* Expanded = Flexible with `fit: tight`. Flexible can be smaller than the space given.
- *"RenderFlex overflowed" – fix?* Wrap in `Expanded`/`Flexible`, `SingleChildScrollView`, or `ListView`; check unbounded constraints. "Constraints go down, sizes go up, parent sets position."
- *ListView vs ListView.builder?* Builder is lazy – builds only visible items. Mention your thumbnail grid with disk caching.

**State management (you list Riverpod, GetX, Provider)**
- *Why Riverpod over Provider?* Compile-safe, no BuildContext dependency, easy testing/overrides, auto-dispose, family providers.
- *GetX trade-offs?* Fast to write, but tight coupling, global state and weaker testability – be honest, it shows maturity.
- *`ref.watch` vs `ref.read`?* watch rebuilds on change (use in build); read is one-off (use in callbacks).

**Dart**
- *Future vs Stream?* One value later vs many values over time. `async/await`, `StreamBuilder`.
- *Isolates?* Separate memory heap; use `compute`/`Isolate.run` for heavy work (e.g. image processing) so the UI thread doesn't jank.
- *null safety, `late`, `?`, `??`, `!`?* Know each in one line.
- *`final` vs `const`?* final = runtime-set once; const = compile-time constant.
- *Mixins, extensions, sealed classes, records, pattern matching (Dart 3)?* One-line definition each.

**Data / networking / storage**
- *How do you call REST APIs?* Dio with interceptors (auth token, retry, logging), model classes with `fromJson`/Freezed, error handling with a result type (relates to your `dart_api_response_kit`).
- *Local storage options?* SharedPreferences (key/value), Drift/SQLite (relational, offline-first), Hive, secure storage for tokens.
- *Offline-first design?* Write locally first, sync queue, conflict handling – straight from RV400 and CineVault.
- *Firebase?* Auth, Firestore (real-time listeners), FCM, Crashlytics.

**Quality / release**
- *Testing?* Unit, widget, integration; mention 148 and 56 tests and CI on GitHub Actions.
- *Performance?* `const`, `ListView.builder`, avoid rebuilding large trees, DevTools profiler, cache images, isolates.
- *What is Shorebird?* OTA Dart code push for Android/iOS – patches without a store release; limits: no native/asset changes.

## Behavioural questions
- *Why Wanbuffer / why this internship?* Be specific: learn from a team, ship to real users, grow into a full-time Flutter role. (Look up their products tonight and add one concrete detail – I did not research the company.)
- *Hardest bug you fixed?* Pick a BLE connection/telemetry decoding issue, or HEIC normalisation, or photo-upload failures. State cause → fix → lesson.
- *Tell me about a time you learned something fast.* BLE/ESC/POS from scratch with no tutorials – read specs, built decoders, wrote tests.
- *Strengths / weaknesses?* Strength: finishing things to a measurable standard (160/160, tests, CI). Weakness: over-polishing; now timebox it.
- *Availability?* "From 1 January 2027." Open to Ahmedabad / GIFT City / remote (as on resume).
- *Expectations on stipend?* Keep it flexible: "I'd like to understand the learning scope first; I'm open to your standard intern range."

## Things to be ready to be honest about
- Your experience is **internship-level (~1 year)** – don't oversell. Say "I built / contributed to", and be clear about what was yours.
- You list Kotlin/Java/Python/TypeScript – only claim depth where you have it.
- If asked about something you haven't used (e.g. Bloc), say: "I haven't used Bloc in production, but I understand it as events → states with streams, and I've used Riverpod for the same separation."

## Questions to ask them
1. What would a Flutter intern work on in the first month?
2. Which state management and architecture does the team use?
3. How are code reviews and mentoring structured?
4. What does the next stage of the process look like, and when?

## Final checklist (morning of)
- [ ] Slot confirmed / join link still valid (check before ~11 AM IST)
- [ ] Camera, mic, charger, Wi-Fi tested
- [ ] Water, notes closed (the AI may flag looking away), resume open on another device
- [ ] Join 5 minutes early
