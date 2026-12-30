---
id: harbor.artifact.check-and-copy
title: Check an image and copy it to another project
when_to_use: An image must be checked for known vulnerabilities, or must go from one Harbor project to another.
applies_to:
  - connector: harbor
    versions: "*"
operations:
  - harbor.health
  - harbor.project.list
  - harbor.repository.list
  - harbor.artifact.list
  - harbor.artifact.info
  - harbor.artifact.vulnerabilities
  - harbor.project.info
  - harbor.project.summary
  - harbor.artifact.copy
---
A tag can move to another image at any time. A digest cannot. Find the digest
once, then use it in every later step. Steps 1 to 4 only read.

## Names

- An image is a project, a repository and a tag or a digest.
- `harbor.repository.list` gives the `name` with the project in front, such
  as `team-a/web/api`. All other reads take `project_name` (`team-a`) and
  `repository_name` (`web/api`) apart.
- Leave `page` out of a list. Then MEHO reads every page.

## Steps

1. **Find the image.** Call `harbor.project.list`, `harbor.repository.list`
   and `harbor.artifact.list`. Copy the `digest` that has your tag.
2. **Is it scanned?** Call `harbor.artifact.info` with the digest as
   `reference` and `with_scan_overview: true`. No `scan_overview`, or a
   `scan_status` that is not `Success`, means: the findings are not known.
   Never report that as "no vulnerabilities".
3. **Read the findings.** Call `harbor.artifact.vulnerabilities`. A row with a
   `fix_version` has a fix. `generated_at` is the time of the scan. An old
   scan does not know new vulnerabilities. A long list comes as a link to the
   stored result: read all of it with `result_query` before you count.
4. **Check the target project.** `harbor.project.info` shows if it is there.
   Its `metadata.public` is a string, `"true"` or `"false"`, not a boolean.
   `harbor.project.summary` shows the space in bytes: `hard` is the limit (-1
   is no limit) and `used` is what is taken.
5. **Copy it.** Call `harbor.artifact.copy` with `project` and `repository`
   of the target, and `from` as `project/repository@digest` of the source.
   It waits for approval.
6. **Check it.** Call `harbor.artifact.list` for the target. The same digest
   must be there.

## What goes wrong often

- `copied: false` is not an error. The target already holds this digest.
- The copy brings all tags of the source image. A tag that the target
  already uses for another image then moves to the new one, or Harbor refuses
  it when the tag is protected. Compare the tags of both sides before step 5.
- A copy into a `public` project makes the image readable for everyone who
  reaches this Harbor.
- The copy works inside one Harbor only.
- When a call fails, call `harbor.health`. A part that is not `healthy`
  explains more than a second try.
