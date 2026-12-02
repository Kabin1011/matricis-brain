# Rules for agents in this repository

1. Write all code, comments, documents and commit messages in ASD-STE100 Simplified Technical English.
   Short sentences. Active voice. One instruction in each sentence. No emoji.
2. Matricis only routes (D-001). It returns subfolder paths with a score, a summary and a commit SHA.
   It does not read or search code for the agent.
3. Do not add MVP-1 features before the week 0 stop rule passes (docs/week0-runbook.md).
4. Hooks must fail open. A hook exits 0 and writes nothing when Matricis is off or has an error.
5. Never store prompt text, file content, tool output or full shell commands in the event log.
   Measurement data stays in %USERPROFILE%\.matricis, never in this repository.
6. Do not rebuild memory capture. claude-mem and Basic Memory are comparison group B (D-004).
7. Week 0 tools use the Python standard library only. Run the tests before a commit:
   `python -m unittest discover -s week0/tests`.
