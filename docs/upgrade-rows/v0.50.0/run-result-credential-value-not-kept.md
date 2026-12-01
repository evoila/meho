## Note
The stored answer of a background run of an operation that reads a secret or makes a credential keeps no value. It keeps the status, the error, the duration and the audit id, and says "MEHO did not keep the value of this answer." No poll of the run gives the value. At each start, MEHO clears the values of such answers stored earlier, and of stored answers of an operation that MEHO cannot find any more, and keeps the rows.

## Action
A script that reads the value from a background run gets the sentence instead. Call such an operation without `async: true` to get its value.
