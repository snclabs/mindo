# Mindo

**A self-directed AI agent that watches your messenger, takes requests and gets the work done on its own.**

[한국어](README.ko.md)

> **Status: early design.** Nothing is released yet. This page describes what
> Mindo is being built to do, not what it does today.

Register an LLM endpoint (URL and token), MCP servers, APIs and a messenger.
From then on Mindo keeps watching the messenger, picks up what people ask
for, plans the work, carries it out, checks the result and reports back —
without someone driving each step.

## What it is being built to do

- **Work from registration alone.** LLM endpoints, MCP servers, APIs and
  messengers are connected by configuration, with no code changes. The
  messenger is watched around the clock and no request is dropped, also
  across restarts.
- **Finish what it is given.** A goal or a request — a task, a document
  (PDF, PowerPoint, Excel, Word), a change to a registered resource such as
  a code repository — is planned, executed and verified end to end, and the
  result comes back in the messenger.
- **Watch, report and fix.** Work in progress and registered targets are
  monitored. Problems are reported in the messenger and the needed fix is
  carried out. Improvements Mindo finds on its own are reported as
  proposals.
- **Ask before the irreversible.** Deleting, deploying or sending data
  outside waits for an approval in the messenger. Everything else proceeds
  and is reported.

## Technology

Python, managed with [uv](https://docs.astral.sh/uv/). Python has the most
mature libraries for generating office documents and first-class SDKs for
MCP and LLM APIs, and `asyncio` keeps messenger watching and concurrent work
in one process.

## Roadmap

- [ ] Requirements
- [ ] Design
- [ ] First messenger, LLM and MCP registration
- [ ] Task loop: plan, execute, verify, report
- [ ] Document generation: PDF, PowerPoint, Excel, Word
- [ ] Monitoring, problem reports and improvement proposals

## License

[Apache License 2.0](LICENSE)
