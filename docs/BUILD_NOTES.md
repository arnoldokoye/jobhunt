# Build notes

jobhunt is the public rebuild of Internship Hunter, a private tool I've used for my own search since March 2026, with 77 applications sent through it. I took my personal data out and kept the rules that worked.

I built jobhunt from November 18 to 20, 2026. I wrote the specs and directed AI coding agents: OpenAI Codex wrote most of the code, and Claude Code planned each milestone and reviewed it on a fresh clone before I accepted it. The repo has about 8,500 lines of Python and 5,700 lines of tests.

## Decisions

- **A person clicks Submit.** My private tool could apply on its own, and that's what I first asked for. I chose to keep a person on the last step. An independent review then pointed out that the rule only lived in an agent's instructions, so the filler now enforces it in code. Against hostile test pages, 207 in-page submit attempts and 92 network write attempts were blocked, and none reached the server. The guard still has gaps, such as a new page that loads before the guard re-attaches, so the person on the last step stays the main safeguard.
- **Every answer traces to your own facts.** The planner fills only what it can point to in your profile and leaves the rest blank for you. On 22 test forms (17 captured from public career sites, 3 Workday replicas and 2 trap pages), it filled 417 of 422 checked fields correctly and never submitted.
- **A GPA minimum is a flag.** If I'm a fit for a job apart from GPA, I still want to see it, so jobhunt lists the job and marks the requirement for review.
- **Workday gets scanned slowly on purpose.** An early full scan hit 1,543 "too many requests" errors from Workday. The scanner now backs off per host, pauses Workday while other boards keep going, and starts with the boards it searched least recently. It still misses my target of a full scan in under 10 minutes.

## What went wrong

Some things went wrong along the way. A background-search test once failed to load its fake server and read 39 real job boards instead, pulling 5,433 postings in about 23 seconds. Tests now confirm the fake server is in place and block outside network access. My first real session in Claude Desktop also found problems that 326 passing tests hadn't: tool calls timed out, and the location filter only lowered scores. When I used jobhunt to apply to Patreon on November 20, it exposed a missing resume upload, which I fixed the next day.

## What I learned

The biggest thing I learned was how to evaluate an agent instead of trusting it. I set up benchmarks and tests first, then checked the agents' output against them. Tests can pass while the thing they protect is broken. One confirmation test still passed with its check deleted, so I added mutation checks that remove each guard and confirm the test fails. I also saw how much the model choice matters for a narrow task. On a 25-row audit of fit checks in my private tool, Claude Haiku matched my answers slightly better than GPT-6.2 Sol (0.67 vs 0.60) at about a thirteenth of the cost.
