# Native live events, not buffered final output

The public SFE emits `session/update` during an active native prompt. Text chunks
append to their message; `agent_message` replaces that message's text, including
shortening or clearing it. The observation contract therefore publishes the
current root text as `text_snapshot`, not invented append-only token deltas.
Clients replace their displayed draft on each snapshot. A draft is provisional.

Only notifications bound to the accepted prompt's run are observable. Updates
received before the insertion acknowledgement remain bounded and are released in
order only after that acknowledgement identifies the run. Foreign session/run,
subagent, native tool contents, reasoning, raw errors and metadata are not exposed.
`native_status` carries only `running`, `requires_action`, `idle`, or `unknown`,
and a validated stop reason for idle. Native idle is **not** proof of process
cleanup or a successful API completion.

The reducer calls a nonblocking bounded enqueue, not an HTTP request. One worker
sends each event in order to the Bridge using the original task, claim and start
grant plus an increasing `event_seq`. The Bridge must durably acknowledge exactly
that identity and sequence. Its durable event cursor is separate from the native
sequence. Task admission and inference are never repeated by event reading or
reconnection. Terminal completion still requires the original model, prompt,
terminal and whole-owned-process cleanup evidence and result submission.

## Long replies and slow observers

Public SFE has separate budgets: at most 65,536 complete input frames and 64 MiB
cumulative native input, with a 256 KiB frame cap. The root text, aggregated
across messages, separately remains limited to 256 KiB UTF-8. Enlarging the
input budget does not enlarge the output or prompt limit. The 512-position
stdio queue applies bounded pipe backpressure rather than dropping a valid
burst; the owner deadline and closing flag still bound its lifetime. Legacy beta15 callers
retain their previous defaults.

The Node keeps at most 64 pending positions. Consecutive **unsent** text snapshots
are replaced by the newest complete snapshot. A native status is an ordering
barrier: text before and after it never merges across it, and statuses are never
discarded. Already-sent snapshots are immutable. This deliberately samples draft
versions, not text content: a shortened or cleared latest snapshot must still
arrive faithfully. It is not an append-token transcript.

Only actual publication receives an event sequence and consumes the Bridge's
4096-event / 16 MiB escaped-JSON quota. Up to 65,536 bounded source observations may
be coalesced. Adjacent text chunks are retained as parts and joined once when sent;
non-tail message edits are rebased at most twice per second and are flushed before
terminal status. The publication worker paces snapshots using the configured native
execution timeout, available byte/event budget and snapshot size, with an initial
100 ms collection window. It reserves pacing capacity for boundary/final events;
status boundaries and final shutdown flush immediately in FIFO order. The
coalescing delay is capped at one second even for a long timeout or large
snapshot: quota pressure never silently delays draft updates for minutes. This
is an internal scheduling bound, not an end-to-end network latency promise.
There is no promise to show every token or every intermediate draft.
The final complete snapshot must be durably acknowledged before the ordinary
terminal result can be accepted. A very long, heavily escaped, or state-heavy stream can still exhaust the hard
quota; that fails explicitly rather than silently omitting states or text.

A slow external SSE reader does not slow or restart native inference: it reads
the Bridge's durable cursor log. If its cursor expires or storage is exhausted,
the reader receives an explicit error, never a fabricated successful ending.
Slow Node-to-Bridge publication keeps the newest unsent draft in bounded memory.
For a `504 BRIDGE_TRANSPORT_UNCERTAIN` response, the Node makes one more attempt
to deliver the same event with the same task, claim, grant, sequence and body.
The Ledger returns the original ACK when the event already committed. Otherwise
it stores the event at that sequence. A conflicting event digest is rejected.
Each HTTP attempt keeps the existing socket-inactivity timeout, and opt-in timing
includes a separate `node.event_ack_retry` stage.

Persistent transport failure, backpressure or a malformed acknowledgement fails
delivery proof and signals cancellation to the active owner. A still-running
publisher is retained with the execution slot quarantined. Without independent
native terminal and cleanup evidence, the final join keeps its bounded wait.
After both are verified, the join follows the existing per-request transport
limits, which do not guarantee a total HTTP deadline. Enqueue remains independent
of network I/O. Inference runs only once.

Fixtures verify delivery before native invocation returns, snapshot replacement,
ACK-delayed event ordering, private-event filtering, errors, limits and no replay
on duplicate starts. Synthetic proof is not evidence of a real logged-in account
or model. No vendor execution is needed for these regressions.
