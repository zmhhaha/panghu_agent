# Original-image diagnostic transport

The pinned Node preload compacts only stdout diagnostic copies. Pi retains the
original `read_inputs` return value and passes its original image bytes to the
model; neither staged inputs nor provider requests are rewritten.

`tool_execution_end.result`, `tool_execution_update.partialResult`, and
`message_start`/`message_end` tool-result messages are recognized only when their
tool name is exactly `read_inputs`. The corresponding `turn_end.toolResults`
and `agent_end.messages` snapshots are recognized before existing duplicate
snapshot removal. Only fixed three-field image blocks (`type`, `mimeType`, `data`) qualify:
standard canonical Base64, PNG/JPEG magic, at most 2 MiB decoded per image,
and at most 64 images per result. Other blocks retain their original limits.
Each eligible image content block retains its metadata; its `data`
field is replaced by `data_omitted: true`, `data_bytes`, and `data_sha256`
when that receipt is smaller than the original block; tiny images remain exact.
The byte count and SHA-256 identify the exact UTF-8 base64 data string, rather
than a decoded or transformed image. Non-image content and tool details remain
exact. Other tools, including film preview receipts that verify original image
data, retain their existing behavior.

The raw stream remains capped at 512 MiB and 100,000 events. A raw line is now
capped separately at 64 MiB, including its newline. After subtracting only the
actual serialized size saved by recognized input images, the original line
must still fit the existing 4 MiB line budget. This check precedes duplicate
snapshot removal, preserving limits on unrelated channels, whitespace, and
other fields. Physical compacted output still has a 4 MiB line and 32 MiB total
budget; large JSON text and repeated text can still exhaust these bounds.

UTF-8 Buffer writes may split characters or contain multiple event lines.
Malformed UTF-8, incomplete final UTF-8, malformed JSON and incomplete JSONL
fail closed. Partial line storage is bounded and counted incrementally.

`runtime_raw_line_limit` distinguishes the absolute raw-line ceiling from
`runtime_output_line_limit` (the permitted non-image raw payload),
`runtime_raw_output_limit` (the raw stream total), `runtime_event_limit`, and
`runtime_output_limit` (the physical compacted output budget). These fixed
codes survive adapter, driver, diagnostics and candidate-probe boundaries;
raw input and provider error text never enter progress events.

The controller verifies the preload file SHA-256 before launch. Changes to
this transport must update `COMPACTOR_SHA256` in the service runtime adapter.
The legacy `pi_worker` transport is unchanged.
