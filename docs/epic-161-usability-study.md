# Usability study: finding and questioning a funding record

Issue #178 tests the proposed 60-second goal. A heuristic review or automated browser check is not a substitute for a study with first-time users. No participant findings or success rates have been collected yet.

## Participants and setup

Recruit three first-time participants from each audience: local campaigners, cycling nonprofit leads, and councillors. This is a small exploratory sample, not a statistically representative estimate. Record actual recruitment and any conflicts or prior experience. Use a fresh browser session and a test clipboard. Do not send requests or questions to a council.

Use a known, verified fixture for each task. Before each session record the build/commit, index build time, reporting year and fixture snapshot. Set up a missing or unverified report and a record with an allocation and source page; do not assume a record or report stays available as the index changes. Keep the fixture and expected answers with the session notes.

Before revealing the landing page, read this instruction: “For the first task, find the named borough and transport record, open its evidence, and identify its reported status. Then copy the full councillor question and paste it into the test clipboard field next to the page. Do not send it.” Assign two participants per audience to do this pointer-first at 100% zoom and one per audience to do the keyboard-only version at 200% zoom as their first exposure. Cover a phone (390 × 844 CSS pixels) and desktop (1280 × 720) across the participants. Keep the clipboard field available throughout so no moderator hint is needed.

## Tasks and timing

Read each task verbatim and avoid demonstrating the interface. The 60-second measure applies only to the common task and its keyboard-only version. Start timing when the participant first sees the landing page. Stop only after they have opened the named record's evidence, identified its reported status, and pasted the full councillor question into the provided test clipboard field. Selecting text without a successful paste is not completion. A timed success requires the correct authority and record, a question that reflects the reported status, and supporting evidence. Any amount, date, reporting period, or reporting basis used in the question must match the fixture. An unsupported or inaccurate draft is a failure regardless of speed.

Tasks 2–4 have no 60-second endpoint; mark their time-to-completion result **not applicable** and record elapsed time separately. Task 5 is the keyboard-only common-task version at 200% zoom. If it follows an earlier common-task attempt, label it a repeat and report it separately from first-exposure results. Record attempt order, task, input method, zoom level, and whether the participant has already seen that fixture. If a participant asks for help, stop the unaided attempt and count it as not completed within 60 seconds; record a later assisted completion separately. If a participant abandons the task or makes no progress for two minutes, stop and record it as incomplete, without omitting it from the results.

1. **All audiences:** Find a named borough and a named transport record. Open its evidence, explain whether the amount is available, committed, spent, or unknown, and copy a defensible councillor question.
2. **Campaigner:** Find the designated borough whose report or relevant figures are unavailable or under review. Explain what is known and preview a request for the missing evidence.
3. **Nonprofit lead:** Compare two designated boroughs with different coverage. Identify a possible follow-up and explain why a borough-wide balance is not automatically cycling money.
4. **Councillor:** Choose the designated allocated record, verify its source and page, and explain how a delivery question differs from a request to allocate money.
5. **Keyboard journey:** Complete the common task without a pointer at 200% zoom. This is a first exposure for the designated participant in each audience and a repeat for the others. Record focus, announcements, reachable controls and any need for assistance.

After each task ask the participant what the date, status and amount mean; whether the money is available for a new cycling scheme; and how they would check the evidence. Ask neutral follow-up questions only after recording the unaided attempt.

## Anonymised results template

For each attempt record an anonymous participant code, audience, device/viewport, input method, task, attempt order (first exposure or repeat), prior exposure to its fixture, elapsed seconds, and whether a 60-second result is applicable. For applicable attempts, record completed within 60 seconds (yes/no). Score authority, record, status, citation, and each amount, date, reporting period, and reporting basis used as accurate/inaccurate/not stated. Also record explanation of availability, errors, assistance and a short observation. Do not record names, contact details or copied personal information. Log each misleading or wrong-authority draft as a defect with build, steps and expected/actual behaviour. Link follow-up issues and repeat the affected task after fixes.

Report counts and timings by task, audience, input method, zoom and device with sample size and limitations. Keep missing results marked **not tested**; do not infer completion from automated tests. The study is complete when all nine participants' attempts are reported, including assisted and abandoned attempts. The 60-second goal is met only if all three first-exposure common-task attempts in each audience (two pointer-first and one keyboard-first) are accurate unaided completions within 60 seconds, and every misleading or wrong-borough defect has a passing retest. Otherwise report the study as complete and the product goal as **not met**; do not describe the goal as achieved based on repeats or assisted completions.
