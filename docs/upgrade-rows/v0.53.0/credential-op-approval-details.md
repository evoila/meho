## Note
Credential-class operations (`credential_read`, `credential_mint`, `credential_write`, `credential_use`) without a dedicated preview builder can now mark specific non-secret scalar inputs with `x-meho-approval-detail: true` in `parameter_schema` so approval cards and agent previews show those allowlisted fields through MEHO's full redaction pipeline while keeping all unmarked inputs hidden. Marks on secret-named inputs, object containers, non-booleans, or positions outside `properties` are rejected at registration and fail closed at call time.

## Action
No action needed. Unmarked credential-class operations keep their existing redacted behavior.
