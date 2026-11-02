# Captured datasheet text search

`/knowledge/search` searches text already captured from PDF/HTML documents. Open it from `/knowledge`. Results cite the source URL, capture time, document version, original section and PDF page when available. The section link opens the complete extracted text; the download link uses the existing integrity-checked source download.

## Retrieval contract

- Searches current document versions only. Historical section URLs remain accessible with a superseded warning for audit purposes.
- All whitespace-separated query terms must match within one original section. Terms may occur in different search chunks. This is passage retrieval, not cross-page inference or a conversational enquiry interpreter.
- Accepts up to 200 characters and 20 distinct terms, with stable section-ID pagination. Results are source passages, not verified product matches or a profit ranking.
- Uses PostgreSQL `simple` full-text parsing plus escaped literal substring matching. The latter supports Thai phrases, part-number fragments and long source tokens without assuming Thai word segmentation. `%`, `_` and SQL-like input are treated as data.
- Search covers every extracted section character. A trigger derives overlapping 8,000-character chunks at 7,000-character intervals on insert/update, and deletes them with the section. The 1,000-character overlap exceeds the maximum query length. Source text and evidence references remain unchanged.
- GIN indexes cover both `tsvector` and `pg_trgm` literal matching. Search results transfer bounded excerpts rather than loading entire long source sections into application memory.
- A matching passage is never added to verified attributes or accepted as product applicability. Existing model/variant evidence and review checks remain required before quoting. Captured documents may contain several models, rejected claims or unrelated information.

## Migration and recovery

Migration `b71d8e4206a9` adds the derived chunk table, triggers and indexes and backfills existing sections. It requires PostgreSQL's trusted `pg_trgm` extension. Downgrade removes only the derived search objects, retaining all original documents, versions, sections, assertions and the extension (which another feature may use). Re-upgrade rebuilds the index from the unchanged sections.

The index is bounded because PostgreSQL limits each tsvector to 1 MB and each lexeme to less than 2 KB. See [PostgreSQL 16 text-search limits](https://www.postgresql.org/docs/16/textsearch-limitations.html). Literal substring queries use the supported [pg_trgm GIN indexes](https://www.postgresql.org/docs/16/pgtrgm.html#PGTRGM-INDEX).

Tests in `tests/integration/test_document_search.py` cover long documents, chunk boundaries, Thai, cross-chunk conjunction, section separation, current versions, pagination, HTML escaping, literal query escaping, backfill/downgrade/source preservation, refresh/deletion and index availability.

## Automatic supplier research

Discovery first retrieves current cached versions using exact model/part-number boundaries and documents already linked to the product by VERIFIED assertions. Verified links are preferred and handle model headings split across PDF lines. Retrieval does not accept proposed links as proof of applicability and does not approve any new specification.

Up to eight distinct versions are queued for analysis before a durable web-fallback job. The discovery event records the versions and whether more cached documents exist; a long document cannot consume the limit with repeated section hits. Each cached job checks the source URL, current-version flag, artifact location and content hash, then runs the existing full-section extraction and independent verification pipeline. It does not send a search excerpt to the extractor.

Web discovery is skipped only when every cached job succeeded and all requested attribute keys have current VERIFIED facts without conflicts. Unverified/incomplete facts, failed cached jobs and pending retries allow the fallback to search the web; cached retries remain in the queue. Whole-catalogue research with no explicit keys still searches the web to discover additional sources. Repeated jobs are deduplicated, and settlement refers to the original research parent so enquiry reevaluation remains connected.

`tests/integration/test_cached_product_research.py` exercises cached-first ordering, full cross-page context, proposal versus verified facts, missing/corrupt/superseded sources, pending-job fallback, idempotence, version limits, exact identifiers and verified links with split headings.

New datasheet files require at least 512 MiB to remain on their destination volume after writing. Low-space capture records an explicit storage-reserve reason and uses the research queue's bounded infrastructure retry policy. Existing content-hashed files remain usable, as do existing evidence and supplier search. This check does not reserve disk space against unrelated concurrent writers.
