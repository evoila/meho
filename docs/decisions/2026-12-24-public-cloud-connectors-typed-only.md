# Public cloud connectors have typed and multi-step operations only

**Status:** Proposed. It is accepted when its pull request is merged.
**Date:** 2026-12-24
**Applies to:** the connectors for Azure (`azure`), Microsoft Entra ID (`entra`) and Google Cloud (`gcloud`), and every later connector for a public cloud.

## In short

- Every operation of a public cloud connector is written by hand: a typed operation, or a multi-step operation made of typed ones.
- MEHO does not import a cloud vendor's API file into these connectors. It refuses an import under their names.
- When an operation is missing, we write it. We do not import a file to fill the gap.
- Other connectors do not change. Importing an API file stays a full way to build a connector.

## Why

- **The API files do not fit.** Azure publishes [Swagger 2.0 files](https://github.com/Azure/azure-rest-api-specs), one set per service and API version. They point to shared files with `$ref`. MEHO converts a Swagger 2.0 file on the command line, but it refuses a `$ref` to another file. Google publishes its own [Discovery format](https://developers.google.com/discovery/v1/reference/apis), which is not OpenAPI. Microsoft Graph has an OpenAPI file, but it is one file of about 44 MB.
- **There are too many operations.** A cloud has thousands. An agent finds the right one in a short list with clear names, groups and hints. In a list of thousands it guesses.
- **The risk level would be a guess.** An import takes the first risk level from the HTTP method. In a cloud API the method says little: an Azure cost query and a Resource Graph query are `POST` calls that only read, and a `PUT` can give somebody rights. A typed operation states what it does (reads, deletes, changes rights, cannot be undone), and MEHO checks the level against that.
- **The answers need care.** Cloud answers come in pages, long jobs and throttling, and some hold keys. Typed operations read every page, follow the job, and leave the keys out.

## What holds it in place

- `accepts_ingested_operations` is `False` on the three connector classes. MEHO then refuses the import, and refuses a call of an imported operation that would run on such a class ([spec-ingestion.md](../codebase/spec-ingestion.md), "Which connector class ingested operations run on").
- `backend/tests/cross/test_public_cloud_connectors_are_typed.py` fails when a public cloud connector of this repository takes imported operations, or when the catalog offers an API file for it. Today that is Google Cloud. A new public cloud connector is added to that test.
- The vendor's API files still have a use: a test in the enterprise pack compares the path and API version of each hand-written Azure call with them.
- The Azure and Entra ID connectors are part of evoila's enterprise pack now ([decision](2026-11-06-microsoft-estate-connectors-leave-the-public-tree.md)). The rule still holds for them.

## What it costs

- A new cloud operation needs a code change and a release. An operator cannot add one alone.
- MEHO covers only the part of a cloud that somebody wrote. The connector pages say what is covered.

## Other options we did not choose

- **Import everything and switch on a few operations.** Each operation still needs a person to check its level, its hints and its answer. That is most of the work of a typed operation, with less control over paging and secrets.
- **Import only the reads.** The HTTP method does not say which calls are reads, and a read can return keys.

## When to look at this again

When a cloud vendor publishes one OpenAPI 3 file per service that states which calls read, change and delete. That needs a new decision record.
