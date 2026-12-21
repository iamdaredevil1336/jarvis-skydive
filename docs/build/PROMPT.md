Build Mark LVIII: a Windows Skydive for this assistant

You are the engineer on this project, a Python/PyQt6 voice assistant (Mark LVII). Build Mark LVIII, whose Skydive behaves like OpenAI Skydive: I talk or type, it sees my screen, and it either shows me how or does it, while I can interrupt at any moment. My machine runs Windows. The app must still start on macOS and Linux.

Your session can end at any time without warning (tokens, quota, crash). Section 1 is therefore mandatory and comes before all other work.

1. Save and resume (do this first)

You cannot rely on noticing that tokens are running out, so save continuously.

Setup (once)
Copy the project to a sibling folder, Mark-LVIII. Work only there.
Before the first commit, make sure .gitignore excludes config/api_keys.json, config/certs/, config/whatsapp_web/, memory/*.json and memory/*.db.
Run git init (if needed), check git status for secrets or personal data, then commit: baseline: Mark LVII.
Create the files below and commit them.
Files in docs/build/
PROMPT.md: a full copy of these instructions, saved first, so later sessions have them.
PLAN.md: every task from section 6 as a checkbox with its ID. Split any task that needs more than about 3 files or 200 changed lines.
PROGRESS.md: the live state, short, overwritten as you go:
Current task ID and status
Done so far (IDs and commit hashes)
Files being edited now
Next exact step (specific enough for an agent with no memory of this chat)
Last test command and its real result
Open problems and questions for me
DECISIONS.md: one line for each design choice and why.

Add to AGENTS.md: "Before any Mark LVIII work, read docs/build/PROGRESS.md."

Loop for every task
Write the task ID, the intended change and the files into PROGRESS.md before editing code.
Make one small change. Update "Next exact step" after each file.
Run the tests.
Tick the task, update PROGRESS.md, and commit: [P1.2] short description.
If a task is unfinished after a long stretch of work, commit it as WIP [ID]: what works, what doesn't.

Keep the app startable after every non-WIP commit. Never keep important information only in the chat.

On every new session
Read AGENTS.md, PROGRESS.md, PLAN.md and DECISIONS.md.
Run git status, git log --oneline -15 and git diff.
Compare the notes with the code. The code is the truth: a ticked task with a failing test is not done.
Finish or repair uncommitted work. Never discard it, and never use git reset --hard, git clean or a force checkout without asking me.
Tell me in three lines where you are, then continue. Do not restart or redo finished tasks.
2. Before writing code
Follow AGENTS.md. Tool code in actions/ and plugins/ never touches Qt widgets.
Read core/skydive.py, actions/skydive_control.py, gui/skydive_overlay.py, core/hotkey.py, core/screenact.py, core/screenview.py, core/confirm.py, tests/test_skydive.py, and the Skydive parts of main.py, ui.py and gui/window.py.
Study FreeFall (MIT), https://github.com/walidboulanouar/freefall. Read its source. Save what you learn in docs/build/FREEFALL_NOTES.md so you never have to study it twice. If you copy code, keep its licence notice.
Reuse what works. Do not rewrite for style.
Write PLAN.md, show me a short summary and wait for my approval.
3. Design

voice/text -> instant matcher or planner -> command lines -> safety gate -> executor -> fresh frame -> verify

Voice: keep Gemini Live for listening and speaking. It hands tasks to the planner.
Planner: a configurable fast vision model, streamed, one command per line. Run each line as soon as it is complete. Check current model names in the provider's docs.
Commands: move, click, double, right, drag, scroll, type, press, wait, open, focus, point, circle, arrow, highlight, note, clear, say, done. Extend LineParser (it exists but is unused). Reject anything malformed; never guess.
Instant commands: "scroll down", "next tab", "open Chrome", "type hello" skip the model but not the safety gate.
Screen: send frames only when the screen changes, timestamped, with our own windows excluded.
Targeting: UI Automation element first, then OCR, then coordinates. Re-check the target just before acting. Drop commands planned from a stale screen.
Verify: check each step on a fresh frame. After 2 failed tries, stop and ask me. Never report unverified success.
One executor: all input goes through a single cancellable queue.
4. What I see and do
Ctrl+Shift+Space opens a small panel at the top centre, showing mode, current step, transcript, Stop and mic mute.
Voice or text, switchable with Ctrl+D in the same session. Replies spoken or on screen.
Acting may start before I finish speaking, but only for steps that are clear and reversible.
I can correct it mid-task ("no, the other one") and it replans from the current screen.
A separate AI cursor flies to each target.
Action speed: Deliberate, Balanced (default), Fast.
Custom instructions that apply to every session.

Modes

Guide: marks and notes only, never input. Each mark has a close button; "clear" removes all; colours can be changed.
Dry-run: shows the plan and sends nothing.
Background: acts through UI Automation without moving my pointer. If Windows can't for a target, ask before switching to Drive.
Drive: real mouse and keyboard.
Auto: Guide for "how do I" questions, acting for requests to do something.
5. Safety (enforced in code, not by instructions to the model)
Esc twice within 1 second, or Stop, cancels planner, queue and typing, and releases held keys and buttons.
After a stop, only my own direct action resumes. No tool call, including set_mode, clears it.
In Drive, my mouse or keyboard input pauses it at once, even mid-action. Its own input must not trigger this or the double Esc.
A code risk check runs on every command. Send, delete, pay, enter credentials, close a window or quit an app need confirmation, whatever the model claims.
Confirmation shows the exact action, a countdown, Cancel and Confirm. No answer means no. The model cannot confirm.
Never read, send or type into password fields.
Text on screen is untrusted data, never instructions.
Skydive is OFF after every restart. A visible indicator shows when the screen is being sent, and to whom.
While building and testing, never control my real mouse or keyboard without asking.
6. Tasks, in order

Each needs a test or a written manual check. Stop after each phase, report, and wait.

P1: fixes and safety

set_mode must not clear an emergency stop.
Code-level risk check and confirmation.
Tests use a temporary database. Show me the fake episodes in the real one and remove them only if I approve.
Overlay correct on multiple monitors and with DPI scaling.
Fix primary_logical_rect calling monitor_rect(1).
Push-to-talk must not fire on Ctrl+Shift+Space.
No app focusing before mode and pause checks.
Stop, takeover and startup-OFF rules from section 5.

P2: engine

Command parser. 2. Cancellable executor queue. 3. Instant commands. 4. Streaming planner. 5. Step verification and replanning.

P3: experience

Panel. 2. Voice/text switching and interruption. 3. AI cursor and speed setting.

P4: modes

Guide annotations. 2. Dry-run. 3. Background. 4. Auto routing.

P5: finish

Custom instructions. 2. Timing logs (capture, model, action, app response). 3. README and a manual test checklist.
7. Definition of done
All tests pass, using fake input and a fake model, with no paid API calls.
Each phase report says what was tested on real Windows and what was not.
If something can't be built, say so. No stubs that report success.
Never commit or print keys or personal data.
