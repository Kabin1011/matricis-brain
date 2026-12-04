# Milestone M6: notes vaults, worktree folders and embeddings

Status: DONE 2026-12-04.

## Goal

The owner asked to index two more folders and to try embeddings:

1. A folder that is not a git repo. It holds one main repo and 18 linked worktrees of it.
2. An Obsidian vault that is a git repo. Approximately 1,000 notes are untracked (not ignored).

All data stays on the owner's machine. Nothing from these folders goes into this repository or to an LLM.

## Router changes

| Change | Owner |
|---|---|
| Index untracked files that are not ignored (`git ls-files --others --exclude-standard`), hashed with `git hash-object` | Codex worker |
| Markdown summaries: front matter `title:`, headings, `[[wiki links]]`, `#tags` | Codex worker |
| A parent folder that is not a repo: index each main repo one level down; skip linked worktrees (they share the repo_id of the main repo) | Codex worker |
| Index stats (units, files, untracked files, duration) and route latency in the dashboard; ROUTE events log the time and the result count, never the query | Codex worker |
| The dashboard graph shows indexed repos and units, import edges, a "Show index" switch and a repo filter | Codex worker |
| Skip nested repositories in the untracked list (git lists them as `name/`; `git hash-object` failed on them) | Opus (found in the live index run) |

## Result

| Check | Result |
|---|---|
| `cargo test --workspace` | 158 pass, 0 fail |
| `cargo clippy --workspace --all-targets -- -D warnings` | clean |
| Folder with main repo and 18 worktrees | main repo indexed once: 28 units, 2,466 files, 17 s; 18 worktrees skipped |
| Notes vault | 60 units, 1,330 files (1,024 untracked), 4 s |
| Route latency on the real index | p50 0.77 ms, p95 0.85 ms |

The vault has no LLM behaviour text, because it holds personal data. Its routing uses the deterministic Markdown
summary only. There is no blind question set for the vault yet.

### Review findings (orchestrator)

1. The first Codex change added no tests (the test count stayed at 153). A second round added 5 tests.
2. A live index of the real vault failed: a nested git repository in the vault was listed as a folder.
   Fixed in `all_files`.
3. The dashboard graph showed only sessions. With no live session it was empty. The index is now in the graph.

## Embeddings

### Static embeddings (Model2Vec), pure Python prototype, no new dependency

Models: potion-base-8M (30 MB) and potion-retrieval-32M (129 MB). Hybrid = reciprocal rank fusion of the FTS5
rank and the vector rank (k = 60, fixed before the run). Both blind sets, n = 30. Results for potion-retrieval-32M:

| Router | recall@5, with LLM text | recall@5, without LLM text |
|---|---|---|
| FTS5 (current) | 0.77 | 0.60 |
| Vector only | 0.57 | 0.47 |
| Hybrid | 0.70 | 0.57 |

potion-base-8M was lower in all rows. Static embeddings do not improve the router. They are not added.
Note: these extra variants were measured on the same blind sets. The sets are now weaker as a test.

### Transformer embeddings (fastembed, ONNX Runtime)

The owner approved the dependency. The auto mode classifier refused the build, because the first build downloads
the ONNX Runtime library. The orchestrator did not work around it. A scratch tool outside the repository embeds the
same texts with bge-small-en-v1.5 and multilingual-e5-small, after the owner runs it once. The decision rule is
fixed before the run: add embeddings to the router only if hybrid recall@5 is higher than 0.77 on n = 30.

Result (owner ran the tool on 2026-12-04, CPU, local). n = 30, recall@1 / recall@5:

| Model | Text | FTS5 (current) | Vector only | Hybrid |
|---|---|---|---|---|
| bge-small-en-v1.5 | with LLM text | 0.50 / 0.77 | 0.30 / 0.53 | 0.47 / 0.63 |
| bge-small-en-v1.5 | without LLM text | 0.27 / 0.60 | 0.20 / 0.50 | 0.30 / 0.60 |
| multilingual-e5-small | with LLM text | 0.50 / 0.77 | 0.30 / 0.40 | 0.47 / 0.63 |
| multilingual-e5-small | without LLM text | 0.27 / 0.60 | 0.13 / 0.40 | 0.27 / 0.57 |

Decision: NOT added. No embedding variant passes the rule (hybrid recall@5 > 0.77). Hybrid with LLM text lowers
recall@5 from 0.77 to 0.63. Unit text was cut at 2,000 characters for the models (they read at most 512 tokens).

Why lexical search wins here: the questions and the LLM behaviour text use the same domain words, and units are
large folders whose single vector mixes many topics. A finer unit (file or section level) can change this. That is
not in scope for MVP-1.
