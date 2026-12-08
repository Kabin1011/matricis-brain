# Rules for agents in this repository

1. Write all code, comments, documents and commit messages in ASD-STE100 Simplified Technical English.
   Short sentences. Active voice. One instruction in each sentence. No emoji.
2. Matricis only routes (D-001). It returns subfolder paths with a score, a summary and a commit SHA.
   It does not read or search code for the agent.
3. Each milestone has a measured stop rule (D-012). Start the next milestone only after the stop rule of the
   current milestone passes. The second brain milestones are S0 to S4 (D-011).
4. Hooks must fail open. A hook exits 0 and writes nothing when Matricis is off or has an error.
5. Never store prompt text, file content, tool output or full shell commands in the event log.
   Measurement data stays in %USERPROFILE%\.matricis, never in this repository.
6. Do not rebuild memory capture or a memory store. Basic Memory is the store of the work log (D-014).
   Matricis writes only verified records. claude-mem stays in comparison group B (D-004).
7. Week 0 tools use the Python standard library only. Run the tests before a commit:
   `python -m unittest discover -s week0/tests`.
