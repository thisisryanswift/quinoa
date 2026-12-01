---
id: qui-ye15
status: closed
deps: []
links: []
created: 2026-12-01T17:39:16Z
type: bug
priority: 2
assignee: Ryan Swift
parent: qui-ju87
---
# Fix CallController ignore-list reconciliation, manual-Recording auto-stop, Meeting auto-link ranking, and NotificationWorker

Address Opus/Astra review findings in quinoa/audio/call_controller.py, notification_worker.py, constants.py:
1. Track observed streams separately from eligible/filtered streams and add reconcile/set_ignore_list() so Settings edits immediately re-evaluate active Calls.
2. Only arm Auto-Stop Countdown when a debounced Call was active during the Recording; debounce new streams during RECORDING so brief mic blips never auto-stop manual Recordings.
3. Fix Meeting auto-link ranking so an imminent Meeting starting within a few minutes is preferred over an in-progress Meeting near its end or already linked.
4. Add plasma-pa / pavucontrol peak-monitor defaults to DEFAULT_CALL_IGNORE_LIST and use case-insensitive matching.
5. Remove redundant cross-thread call_detected_provider read in NotificationWorker and mark suppressed Meeting-started reminders as handled so they do not re-fire mid-meeting.
6. Rename ActiveStream/active_streams (GLOSSARY Avoid term) to CallStream/call_streams (with clean exports).


## Notes

**2026-12-01T17:51:17Z**

Verified 94c3707: Standards & Spec pass. Observed vs eligible streams + set_ignore_list/reconcile_ignore_list, debounced-Call latch for Auto-Stop Countdown, Meeting auto-link ranking, plasma-pa/pavucontrol defaults, thread-safe NotificationWorker suppression, and CallStream/call_streams GLOSSARY rename verified. ./scripts/check.sh --mock passed (224 pytest, 33 cargo mock tests, ruff/mypy clean; real-audio skipped on host without libpipewire-0.3-dev).
