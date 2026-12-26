## Note

A call gets a waiting approval request back only when it comes from the same sign-in session and the same login client as the first call, with or without a retry key. A person who signs in again, or who asks through another client, gets a new request.

## Action

Nothing, unless a script signs in again and counts on the id of the earlier request. Then keep one sign-in, or accept the new request id.
