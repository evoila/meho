## Note
postgres.query accepts a `sql` text of at most 1,048,576 characters. MEHO answers `invalid_params` for a longer text and opens no connection.

## Action
None for normal queries. Make sure that scripts and agents send a `sql` text of at most 1,048,576 characters.
