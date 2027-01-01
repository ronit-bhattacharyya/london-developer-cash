# Usability study: finding and questioning a funding record

Issue #178 tests the proposed 60-second goal. A heuristic review or automated browser check is not a substitute for a study with first-time users. No participant findings or success rates have been collected yet.

## Participants and setup

Recruit three first-time participants from each audience: local campaigners, cycling nonprofit leads, and councillors. This is a small exploratory sample, not a statistically representative estimate. Record actual recruitment and any conflicts or prior experience. Use a fresh browser session and a test clipboard. Do not send requests or questions to a council.

Use a known, verified fixture for each task. Freeze one build/commit, index build time, reporting year and fixture snapshot for all nine participants' first-exposure attempts. If a session uses a different build, index or fixture snapshot, report it separately and do not pool it into a product-goal claim; restart all nine first exposures on one frozen version to make that claim. A change to the timed journey requires nine fresh first exposures on the changed build; defect retests alone do not establish the goal for that build. Keep the fixtures and expected answers with the session notes.

Before the session, assign the exact borough and record fixtures to each task and prepare the script with those names filled in. Use this identical common-task script for Tasks 1 and 5: “Find [borough] and [transport record], open the record's evidence, identify its reported status, then copy the full councillor question and paste it into the test clipboard field next to the page. Do not send it.” Read the target names before revealing the landing page. Assign two participants per audience to do Task 1 pointer-first at 100% zoom and one per audience to do Task 5 keyboard-only at 200% zoom as their first exposure. Cover a phone (390 × 844 CSS pixels) and desktop (1280 × 720) across participants. Keep the clipboard field available throughout so no moderator hint is needed.

## Tasks and timing

Read each task verbatim and avoid demonstrating the interface. Tasks 1 and 5 use the identical common-task script above. A participant's first common-task variant must happen before any other tracker task or demonstration; anyone with prior tracker exposure is not eligible for a first-exposure result. Start timing when the landing page first appears after the full prompt and target names. Stop only after the participant opens the named record's evidence, identifies its source-reported status, and pastes the full question into the test clipboard. Selecting text without a successful paste is not completion. A timed success requires the correct authority, record, source-reported status and citation, plus a question whose amounts and reporting details match the fixture. Score availability separately after timing; do not add an availability judgment to the timed task. An unsupported or inaccurate draft is a failure regardless of speed.

Tasks 2–4 have no 60-second endpoint; mark their time-to-completion result **not applicable** and record elapsed time separately. Task 5 is the keyboard-only common-task version at 200% zoom. If it follows an earlier common-task attempt, label it a repeat and report it separately from first-exposure results. Record attempt order, task, input method, zoom level, and whether the participant has already seen that fixture. If a participant asks for help, stop the unaided attempt and record it as assisted; for Tasks 1 and 5 only, also score the unaided timed result as not completed within 60 seconds. If a participant abandons the task or makes no progress for two minutes, stop and record it as incomplete, without omitting it from the results.

1. **All audiences:** Pointer-first common task at 100% zoom. Use the exact shared script with the assigned borough and transport record.
2. **Campaigner:** Find the designated borough whose report or relevant figures are unavailable or under review. Explain what is known and preview a request for the missing evidence.
3. **Nonprofit lead:** Compare two designated boroughs with different coverage. Identify a possible follow-up and explain why a borough-wide balance is not automatically cycling money.
4. **Councillor:** Choose the designated allocated record, verify its source and page, and explain how a delivery question differs from a request to allocate money.
5. **Keyboard journey:** Use the same exact common-task script and assigned fixture without a pointer at 200% zoom. This is a first exposure for the designated participant in each audience and a repeat for the others. Record focus, announcements, reachable controls and any need for assistance.

Use this run order and participant checklist. Each participant completes their first common-task variant before Tasks 2–4, then completes their assigned audience task, then completes the other common-task variant as a repeat.

| Audience and participant codes | First common task | Assigned audience task | Common-task repeat |
| --- | --- | --- | --- |
| Campaigners C1–C2 | Task 1, pointer | Task 2 | Task 5, keyboard |
| Campaigner C3 | Task 5, keyboard | Task 2 | Task 1, pointer |
| Nonprofit leads N1–N2 | Task 1, pointer | Task 3 | Task 5, keyboard |
| Nonprofit lead N3 | Task 5, keyboard | Task 3 | Task 1, pointer |
| Councillors K1–K2 | Task 1, pointer | Task 4 | Task 5, keyboard |
| Councillor K3 | Task 5, keyboard | Task 4 | Task 1, pointer |

After timing, ask the participant what the date, status and amount mean, whether evidence establishes availability for a new scheme, and how they would check the evidence. Score fixture-specific judgments: Task 2 passes only if an unavailable or under-review figure is reported as unknown rather than zero; Task 3 passes only if the coverage difference is identified and a borough-wide balance is kept distinct from a transport pot; Task 4 passes only if delivery and allocation questions are distinguished. Record these pass/fail outcomes separately from timing. Ask neutral follow-up questions only after recording the unaided attempt.

## Anonymised results template

For each attempt record an anonymous participant code, audience, device/viewport, build and index snapshot, input method, task, attempt order, prior fixture exposure, zoom, elapsed seconds, and whether timing applies. Record the timed pass/fail where applicable. Score authority, record, source-reported status, citation, amount, date, reporting period, and reporting basis as accurate/inaccurate/not stated; also score availability and the Task 2–4 judgments above. Record assistance, errors and a short observation. Do not record personal information. Log each misleading or wrong-authority draft with build, steps and expected/actual behaviour. Retests after fixes stay separate from first-exposure results.

Report counts and timings by build/index snapshot, task, audience, input method, zoom and device. Keep missing results marked **not tested**; do not infer completion from automated tests. The required checklist has 27 attempts: each participant's first common-task variant, assigned audience task, and common-task repeat. The study is complete only when all 27 are reported, including assisted and abandoned attempts. If any attempt is missing or first exposures span versions, report the study as **incomplete** and the product goal as **not established**. For a complete study on one frozen version, the 60-second goal is met only if all nine first-exposure common-task attempts (three per audience, two pointer-first and one keyboard-first) are accurate unaided completions within 60 seconds, and every misleading or wrong-authority defect has a passing retest. Otherwise report the product goal as **not met**; do not count repeats or assisted completions.
