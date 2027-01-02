# Epic #161 usability study session kit

Use this kit with the [study protocol](epic-161-usability-study.md) for issue #178. It is a facilitator pack; it contains no participant findings. Complete the frozen-build and answer-key fields before recruitment, then fill the results sheets during observed sessions.

## Study setup

- **Sample:** 9 first-time users: 3 local campaigners, 3 cycling nonprofit leads, and 3 councillors. This is a small formative sample; do not present it as statistically representative.
- **Coverage:** follow the protocol's fixed assignment: C1, C3, N1, N3, K1, and K3 use a phone at 390 × 844 CSS pixels for first exposure; C2, N2, and K2 use a desktop at 1280 × 720. C1/C2, N1/N2, and K1/K2 do the pointer-first timed task; C3, N3, and K3 do the keyboard-only task first at 200% zoom. Use a study-owned external keyboard for those phone keyboard sessions and record the device, keyboard, and effective zoom. Do not generalise the result to desktop keyboard-first use.
- **Session length:** allow 35–45 minutes, including consent, three task attempts, and short follow-up questions. The common task is attempted twice in the two input modes specified by the protocol.
- **Freeze before the first session:** record the deployed preview URL, commit SHA, index build time, source snapshot, browser/device, and the completed answer key. All nine first exposures must use the same build and index.
- **Materials:** a study-owned device, a local blank test field for pasted questions, this kit, the source PDFs/pages named in the answer key, and a timer. Do not use a participant's clipboard or send a question to a council.

The common timed task is repeated as a keyboard journey: C3, N3, and K3 do the keyboard version first; the other participants do it as a repeat after their audience task. Follow the order and scoring rules in the study protocol. Keep first attempts separate from repeats. If a study-owned external keyboard or the required zoom cannot be set up for the assigned phone session, record the deviation and reschedule that first exposure rather than substituting an unrecorded device or mode.

## Invitation text

> We are testing a London funding tracker with people who may use it. We are testing the interface, not your knowledge. The session takes about 35–45 minutes and includes finding public council evidence and drafting a question that will not be sent. Taking part is voluntary; you can pause or stop at any point. We will not record audio or video. We will take coded notes about task outcomes and device use. The small participant groups mean someone familiar with the project might infer who took part, so results will be reported in aggregate and identifying details removed. Before you decide, we will give you the study privacy notice and explain how to withdraw.

Use the controller-approved privacy notice and consent record required by the study protocol. Do not recruit or collect study data until the data controller and lawful basis are confirmed.

## Moderator opening

Read this before showing the tracker:

> Thanks for taking part. We are testing the tracker, not you. I will give you tasks and mostly watch without helping. Please say what you are looking for and what you expect to happen. You can ask to stop at any time. We will not send any question you draft. Is there anything you want clarified before we begin?

Record consent separately from the coded results. Do not collect names, contact details, employer details, or other direct identifiers in the session sheet. Do not coach the participant or confirm whether an answer is right until the task attempt has ended.

## Task cards

### Task A — common 60-second journey

Read the target borough and record before opening the landing page. Use the same wording for all first exposures and repeats.

> Find **Southwark** and the **Mandela Way cycle infrastructure** record. Tell me what you found and what evidence supports it. Prepare a question for the council about the record and paste it into the study test field. Do not send it.

Start the timer when the landing page first appears after the whole prompt. Stop when the participant says they are finished after pasting their question. If they ask for help, record an assisted attempt and stop the unaided timer. Stop at 60 seconds for the timed outcome, then let them continue untimed if they wish.

### Task B — campaigner: missing or under-review evidence

Before sessions, fill the brackets using the frozen build and a current authority-source check. Choose a borough where the tracker has a relevant missing or under-review evidence state. Do not choose one based only on an empty result list.

> You are a local campaigner checking **[borough]** for **[reporting year or evidence type]**. Find what the tracker can verify, explain what remains unknown, and prepare a question asking the council for the missing evidence. Paste the preview into the study test field. Do not send it.

Passing requires the participant to describe the gap as unknown or under review, not as zero, and to prepare a request for the missing evidence without inventing a source, amount, or publication status.

### Task C — nonprofit lead: compare coverage

Before sessions, fill the brackets with two boroughs whose coverage differs in the frozen build. Record the exact coverage facts and reporting periods in the answer key.

> You are preparing a short follow-up for **[borough A]** and **[borough B]**. Compare what the tracker can support for each borough, explain what the comparison does not establish, and identify one evidence-based follow-up.

Passing requires the participant to identify the coverage difference, keep a borough-wide balance separate from a transport pot, and avoid treating a missing result as zero or comparing incompatible reporting periods or bases.

### Task D — councillor: verify evidence and explain an allocation

> A resident asks about the Mandela Way cycle infrastructure record in Southwark. Find the record, verify it against the cited council source, and explain what question you would ask about delivery. Is the amount shown necessarily available to allocate to a different project?

Passing requires opening or reaching the cited source and page, identifying the source row, and distinguishing a delivery question about an allocated record from a request to allocate money. An “unspent” amount alone does not establish that it is unallocated or available for a new scheme.

## Facilitator answer key — freeze and recheck before use

The common task was checked against the GCS-hydrated, SHA-256-verified source snapshot on **2 January 2027**. Recheck the document and values against the source before the study; if the source or index changed, update the key and freeze a new study snapshot.

| Field | Expected fact |
| --- | --- |
| Authority | Southwark, LPA code `E09000028` |
| Record | Mandela Way cycle infrastructure; S106 |
| Source URL | <https://www.southwark.gov.uk/sites/default/files/2026-12/Infrastructure-Funding-Statement-2025-2026.pdf> |
| Page | 43 |
| Verbatim row label | `Mandela Way cycle infrastructure £250,000` |
| Source-reported figures | £250,000 allocated; £100 spent; £249,900 unspent |
| Key limitation | The record is allocated unspent S106. The reported unspent amount does not establish that it is available for a new or different scheme. |
| Acceptable question direction | Ask about delivery status, the scope/restrictions of this allocation, or the reporting basis/date. Do not claim the balance is freely available or ask to allocate it again without evidence. |

For Tasks B and C, record the boroughs, exact UI labels, source checks, reporting periods, and expected interpretation here before recruiting:

| Task | Borough(s) and frozen UI state | Source and answer-key facts | Build/index snapshot |
| --- | --- | --- | --- |
| B — missing evidence |  |  |  |
| C — comparison |  |  |  |

## Attempt record

Make one copy of this sheet per attempt. Use the participant code only.

```text
Participant code: ______   Audience: campaigner / nonprofit lead / councillor
Task: A first / A repeat / B / C / D       Date: ______
Build commit: __________   Index snapshot: __________   Device / viewport: __________
Input: touch / pointer / keyboard only   Zoom: ______   Prior exposure to this fixture: yes / no

Unaided? yes / no / not applicable     Assistance or interruption: ____________________
Elapsed seconds (A only): ______       Within 60 seconds: yes / no / not applicable
Completed task: yes / no               Task-specific pass: yes / no / not applicable

Evidence view: authority correct? ___  record correct? ___  status correct? ___
Source URL reached? ___  page correct? ___  row label correct? ___
Question/paste: correct authority? ___ record? ___ amount/period? ___ qualification? ___
Availability understood? yes / no / unclear / not asked
Wrong borough, unsupported claim, or misleading draft? ______________________________
Observed errors / focus issues / participant wording (redact identifying details):
________________________________________________________________________________
Moderator follow-up, asked after the unaided attempt: ________________________________
```

For Tasks B–D, score every required field against the frozen answer key. Mark fields that are unavailable as **not applicable**, not as a participant failure. Keep Task A's timer result separate from the evidence and question accuracy scores.

## Study summary template

Complete this only after the observed sessions. Keep unobserved fields blank or mark them **not tested**.

```text
Study build / index: __________________________    Sessions completed: ___ / 9
Participants by audience: campaigners ___ / 3; nonprofit leads ___ / 3; councillors ___ / 3

First-exposure timed attempts: ___ / 9 accurate unaided completions within 60 seconds
Task A median time (report device/input groups separately): __________________________
Task B outcomes: _________________________________________________________________
Task C outcomes: _________________________________________________________________
Task D outcomes: _________________________________________________________________
Wrong-borough or misleading drafts: ________________________________________________
Linked defects and retests: ________________________________________________________
Limitations / missing attempts / build changes: ____________________________________
Product goal: met / not met / not established
```

Do not claim the 60-second goal is met unless all nine first-exposure timed attempts are accurate, unaided completions within 60 seconds on the same frozen build and index, and every misleading or wrong-borough defect has passed the protocol's retest. Report device, audience, input method, and small-sample limitations with the outcome. Participant sessions and findings remain outstanding until real sessions have been run and this summary is completed.
