**Unreleased**

* Keep valid scheduled polling checkpoints on upgrade and stabilize the starting point for a new asset or a checkpoint that needs repair.
* Reject provider pages that exceed the requested count while preserving the released limits for finding queries and direct polls.
* Return all matching related findings from a single paginated query.
* Resume capped SQS polls at the unprocessed findings and acknowledge each message after all its findings are saved or their rejections are logged.
* Continue processing other findings after an individual write fails. Log invalid findings and retry other failed writes for up to three attempts before reporting them for recovery.
* Reject malformed SQS messages without interrupting ingestion of other messages in the batch.
* Stop returning action-scoped AWS credentials in action results. Pass the original credentials directly to any downstream action that needs them.
