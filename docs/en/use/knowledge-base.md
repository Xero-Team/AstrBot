# Knowledge base

A knowledge base chunks documents, stores vectors, and retrieves related passages during chat. This fork documents only the current workflow. Legacy paths are unsupported.

Open **Knowledge Base**. Profile binding is **Config → AI → Knowledge Base**.

![Knowledge base preview](https://files.astrbot.app/docs/en/use/image-3.png)

## Prepare models

1. Open **Providers** and add an **Embedding** source. Built-in types include OpenAI-compatible, Gemini, NVIDIA NIM, Ollama, and Volcengine.
2. Optionally add a **Rerank** source. Built-in types include vLLM-compatible, Xinference, Bailian, and NVIDIA.
3. Save, then open **Knowledge Base**, create a base, and pick the embedding model (rerank is optional).

After you choose an embedding model, do not change that provider's **model name** or **vector dimension**. Existing vector indexes are not migrated. Recall will fail or error. If built-in NVIDIA defaults change, saved Provider rows and existing indexes are not migrated either.

## Upload and chunking

Upload after create. Select files, or drop a whole folder (for example a Markdown tree). Nested directories are collected recursively. A request accepts at most 100 files, each file may be up to 128 MiB, and the complete multipart request may be up to 512 MiB. These are resource boundaries, replacing the former 10-file batch rule.

Once the server accepts an upload, its progress appears above the saved documents. Reopening **Documents** after a refresh or in another tab automatically resumes progress for any upload task still running on the server.

![Upload files](https://files.astrbot.app/docs/en/use/image-4.png)

Uploads can override chunk settings. Knowledge-base settings also store defaults:

| Field           | Default | Role                                 |
| --------------- | ------- | ------------------------------------ |
| `chunk_size`    | `512`   | Approximate characters per chunk     |
| `chunk_overlap` | `50`    | Overlap so sentences are not cut off |

For uploads and URL imports, `chunk_size` is 1-8192 and `chunk_overlap` is 0-8191; the overlap must be smaller than the chunk size. All three import paths use `batch_size` 1-128, `tasks_limit` 1-8, and `max_retries` 0-10. AstrBot accepts at most two knowledge-base ingestion jobs at once, so it can make at most 16 embedding requests concurrently. When capacity is full, the Dashboard returns a retry-later error before it reads the request body, creates an ingestion task, or copies files to the task staging directory. Extracted URL text is also rejected before cleaning or chunking when it exceeds 128 MiB.

When URL content cleaning is enabled, concurrent chunk requests are released at the configured RPM interval instead of waking all waiting requests in one burst. Set `max_rpm=0` to disable this pacing.

Each cleaning-model reply must contain one or more non-empty `<repaired_text>...</repaired_text>` blocks or a single `<discard_chunk />`. Leftover text, nested tags, blank blocks, or mixed markers count as format errors. Each chunk gets at most five attempts by default (the initial call plus four retries). If no valid result is produced or a model call fails, the import fails fast with guidance to switch to a cleaning model that follows the output format or disable content cleaning and retry, instead of falling back to the original chunk.

Markdown is split on headings. Uploading the same file identity or the same canonical URL **replaces** the existing document instead of appending a snapshot. An unchanged SHA-256 skips embedding (`unchanged`). URL identity is the SHA-256 of the canonical URL; `http` and `https` are distinct. Changing `chunk_size` / `chunk_overlap` does not change the hash; use **Reindex** on the document list or document detail to rebuild chunks. Documents without a stored source cannot be reindexed. Changing the embedding model or dimension is not migrated; reindex returns 400. Create a new knowledge base or re-upload. FAISS is the default vector store on Linux/macOS; Windows defaults to the NumPy-backed exact backend because FAISS has no Python 3.15 wheels there (see below). There is no directory watch or automatic sync. Older URL imports have no recoverable source URL; delete and import again. Original files and extracted URL text are stored under `data/knowledge_base/` and included in backup.

An upload writes the document store, metadata, and local vectors together. Any step that fails runs compensating cleanup: after the API reports failure, that document must not stay queryable. Storage is SQLite in the runtime directory plus backend-specific vector indexes under `data/knowledge_base/`. It is a single-process, single-node deployment. Runtime startup enforces that with `data/astrbot.lock`; on POSIX it also locks the `data/` directory, so deleting the lock file cannot bypass the singleton. SQLite WAL and `busy_timeout` are not an instance lock. The operating system releases this advisory lock when the process exits, and a leftover lock file does not mean an instance is still running. If Compose mounts the same `./data` into a second full instance, the later container is expected to fail.

The Dashboard task id returned by a file upload, pre-chunk import, or URL import can be queried after a normal restart. Task progress and results are retained for seven days, with at most 1,000 completed, failed, or interrupted task records kept. Work that was pending or processing when AstrBot stops is reported as `interrupted`; it is not resumed automatically. Its task slot and upload staging directory are released during cancellation. The document list remains the source of truth for material that completed before the interruption.

## OCR and external extraction

The default parsers only extract text that is already present in the file, so
scanned PDFs and images yield nothing. To ingest them, enable OCR or point
AstrBot at an external extraction service. Configure both under
`Config → select a profile → AI → Knowledge Base` or in `data/cmd_config.json`:

| Key                                       | Default | Role                                                                              |
| ----------------------------------------- | ------- | --------------------------------------------------------------------------------- |
| `knowledge_base.extraction.ocr_enable`    | `false` | OCR images and text-free scanned PDFs with Tesseract                              |
| `knowledge_base.extraction.ocr_languages` | `eng`   | Tesseract language argument, for example `eng+chi_sim`                            |
| `knowledge_base.extraction.tika_url`      | empty   | When set, every document is extracted by this Apache Tika (or compatible) service |

OCR is optional. Install `pytesseract` and the Tesseract binary yourself; when
OCR is enabled but the engine is missing or fails, the upload fails with a
precise message instead of a generic parse error. OCR only runs when the built-in
parsers return no text, so text-based PDFs are not re-processed. When `tika_url`
is set it takes precedence for every format, which lets operators handle rich
formats and scanned files without bundling heavy models locally. Input size,
page, and response bounds are enforced, and a failed upload still runs the
compensating cleanup that keeps a partial document out of the index.

## Vector store backends

Each knowledge base keeps its document store and metadata in SQLite; only the
vector index is backend-specific. Select the backend with
`knowledge_base.vector_store` (default `faiss` on Linux/macOS and `exact` on
Windows, where FAISS currently has no Python 3.15 wheels):

| Value   | Index file    | Notes                                                               |
| ------- | ------------- | ------------------------------------------------------------------- |
| `faiss` | `index.faiss` | Default on Linux/macOS. Single-node local FAISS index.              |
| `exact` | `index.npz`   | Default on Windows. Pure NumPy exact search; suited to small bases. |

Changing the backend does not migrate an existing index: the new backend looks
for its own file, so reindex or re-upload after switching. The `VectorStore`
contract (insert, batch insert, retrieve, delete, count, close) lives in
`astrbot/core/db/vec_db/base.py`, and `create_vector_store` is the single
selection point, so a networked backend such as pgvector or sqlite-vec can be
added later without changing the knowledge base.

## Attach to a session

Chat does not search every knowledge base you created. You must name them on the profile or a rule.

### Profile

**Config → select a profile → AI → Knowledge Base**:

| Field                         | Default | Notes                                                           |
| ----------------------------- | ------- | --------------------------------------------------------------- |
| `knowledge_base.names`        | Empty   | Default knowledge-base names for this profile. Multi-select     |
| `knowledge_base.fusion_top_k` | `20`    | Rows kept after multi-base fusion                               |
| `knowledge_base.final_top_k`  | `5`     | Rows injected or returned                                       |
| `knowledge_base.dense_weight` | `0.9`   | Dense-vs-sparse weight in fusion (`0`–`1`; higher favors dense) |
| `knowledge_base.agentic_mode` | Off     | Next section                                                    |

Empty `knowledge_base.names` means this profile does not retrieve. Different profiles can bind different lists. See [Configuration profiles](./config-profiles).

### Custom rules

`kb_config.kb_ids` on a rule overrides the profile list. An empty list means **this session uses no knowledge base**. You can also set `top_k`. See [Custom rules](./custom-rules).

The **Retrieval** tab on the knowledge-base page can test recall without sending a group message.

## Agentic retrieval

Default (`knowledge_base.agentic_mode = false`): every LLM request retrieves against the user text and injects hits as temporary context. Automatic retrieval is skipped for scheduled tasks.

When Agentic is on: retrieval becomes the `astr_kb_search` tool and the model decides when to call it. During a scheduled task the model can still choose to query the knowledge base. The model must support function calling, and the tool panel must not disable that tool. See [Function calling](./function-calling).

Use Agentic when some turns need documents and some are small talk. Use default injection when almost every turn on this profile should ground in the corpus.

## Common misconfigurations

1. The knowledge base exists, but profile `knowledge_base.names` is still empty.
2. You changed the embedding model or dimension and kept the old index. Reindex refuses that case; it does not silently corrupt the index.
3. A custom rule `kb_ids` points at a deleted base, so retrieval looks dead.
4. Agentic is on, but the model cannot call tools or the Prompt forbids the tool.
5. A failed upload is still searchable — treat that as a defect, clean up, and re-upload.

If this happens, do not upload the same file again immediately:

1. Open the knowledge-base document list and delete the residual document;
2. Check the AstrBot startup log and errors around the upload time;
3. Use the **Retrieval** tab to confirm that the residual content is gone;
4. Upload the file again. If deletion fails or the index is inconsistent, back up `data/knowledge_base/` and the runtime directory, stop AstrBot, and contact the maintainer. Do not edit vector index files by hand.
