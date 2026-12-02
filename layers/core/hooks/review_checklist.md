Checklist (each item caught a real defect that my own tests missed):
1. External contract read in full: WebFetch truncates large pages (Bot API: 100k of 620k chars),
   so download and grep every field and method used; subagent summaries are leads, not sources.
2. Libraries read for what they accept and where data goes, not only how to call them
   (a secrets decoder that also takes literals; a proxy that sends the token over plain HTTP).
3. Time precision and equal values: second-precision timestamps tie; ordering needs a tiebreaker.
4. Redelivery and crash between write and acknowledgement: replay of a whole batch.
5. Failure classes: permanent vs transient errors, poison item blocking a queue, explicit
   "retry later" answers, long outages, state that ages (offsets, caches).
6. Concurrency: every background goroutine writing the same tables; READ COMMITTED windows;
   a test on two connections for each order. Re-check after every fix, a fix can open a race.
7. An invariant must hold on every write path, not only where it is enforced first.
8. NULL or empty used with two meanings (absent filter vs "no value").
9. Deployment order: binary before migration, readiness, config values by enum not by string.
10. Every claim in README or a PR description backed by a negative test.
11. Requirement wording from the source ticket; a reinterpretation is a question to the user.
