# PipeVerify AI project rules

- Implement only the stage requested by the user. Stage 1 must run without LLM keys or external services.
- Keep the formal IR, deterministic compiler, executor, and verifier independent of UI, LLM providers, Airflow, and databases other than the isolated local test executor.
- Compile SQL only from explicit allowed operations and validated identifiers. Never run arbitrary user SQL or generated Python.
- Every contract needs provenance, applicability, and confirmation status. Only confirmed contracts can decide pass/fail.
- Keep the verification oracle independent from generated SQL. A successful query is not proof of functional correctness.
- Preserve user input files. Use in-memory execution for examples and tests.
- Treat `PipelineSpec` 1.0 in `backend/models.py` and the rules in `backend/spec_validation.py` as the single formal source of truth. Add new operations or contracts as typed variants with explicit validation and tests; never evaluate code from a specification.
- Change `format_version` only with an explicit migration decision and updated JSON examples.
- Test correct and intentionally faulty pipelines. Report actual executed tests; never infer success from code inspection.
- Document architectural changes briefly in docs/DECISIONS.md and stage status in docs/PROGRESS.md.
- Keep `agents/` optional and one-way: it may import `backend`, but the deterministic core must never import an LLM provider or LangGraph.
- Give external models only the user's task text and validated source metadata. Never attach CSV rows or other table contents without a separate user authorization.
- Require explicit user confirmation before the architect runs. Agent-produced contracts remain proposed until independently confirmed; a generated PipelineSpec is not a verified pipeline.
- Keep repair proposals typed and allowlisted. A repair must preserve requirements, targets, and contracts; the deterministic verifier alone determines success.
